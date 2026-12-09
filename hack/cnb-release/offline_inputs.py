"""Bounded immutable metadata and actual attempt-specific GitHub API reads."""
import hashlib,importlib.util,io,json,os,stat,sys,zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request,ProxyHandler,HTTPRedirectHandler,build_opener
import continuation_contract as c

MAX_ZIP=64*1024**2
PUBLIC_SOURCE_REPOSITORIES=frozenset({'goodrain/rainbond','goodrain/rainbond-console','goodrain/rainbond-ui',
    'goodrain/rainbond-operator','goodrain/rainbond-chart','facebook/zstd'})


def configured_repository(environment,name,default):
    value=environment.get(name,default)
    c.require(isinstance(value,str) and c.REPOSITORY.fullmatch(value) and '..' not in value,
        'trusted repository configuration is invalid')
    return value.lower()


def roi_repository(environment):return configured_repository(environment,'ROI_REPO','goodrain/roi')


def github_token(repository,environment):
    c.require(isinstance(repository,str) and c.REPOSITORY.fullmatch(repository),'repository is not approved')
    repository=repository.lower();current=environment.get('GITHUB_REPOSITORY','').lower()
    private={roi_repository(environment),configured_repository(environment,'E2E_REPO','goodrain/rainbond-e2e-tests')}
    if repository==current or repository in PUBLIC_SOURCE_REPOSITORIES:
        token=environment.get('GITHUB_TOKEN')or environment.get('GH_TOKEN');message='current-repository credential unavailable'
    else:
        c.require(repository in private,'repository is not approved for cross-repository reads')
        token=environment.get('CROSS_REPO_RELEASE_TOKEN');message='existing cross-repository credential unavailable'
    c.require(isinstance(token,str) and 0<len(token)<=8192 and not any(x in token for x in('\n','\r','\x00')),message)
    return token


def source_environment(environment):
    # Source compilation and public fetches never inherit GitHub credentials or
    # injected Git headers/traces. The private fetch adds one exact URL header.
    names={'GH_TOKEN','GITHUB_TOKEN','CROSS_REPO_RELEASE_TOKEN','E2E_READ_TOKEN','GIT_ASKPASS','GIT_CURL_VERBOSE'}
    value={key:item for key,item in environment.items()if key not in names and not key.startswith(('GIT_CONFIG_','GIT_TRACE'))}
    value.update(GIT_TERMINAL_PROMPT='0',GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull)
    return value


def storage_redirect(url):
    c.require(isinstance(url,str),'unexpected GitHub storage redirect')
    host=c.https(url).hostname
    c.require(host.endswith(('.blob.core.windows.net','.actions.githubusercontent.com','.githubusercontent.com'))
        or host in('productionresultssa0.blob.core.windows.net','results-receiver.actions.githubusercontent.com'),
        'unexpected GitHub storage redirect')
    return url


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


class Resolver:
    def __init__(self,root,environment=None,*,api=None,public=None):
        self.root=Path(root).absolute();c.require(not self.root.is_symlink())
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.environment=dict(os.environ)if environment is None else environment
        self.api_override=api;self.public_override=public;self.artifacts={}
    def api(self,path):
        c.require(isinstance(path,str)and path.startswith('/repos/')and not any(x in path for x in('\n','\r','\x00','\\','..')))
        if self.api_override is not None:return self.api_override(path)
        parts=urlsplit(path).path.split('/');c.require(len(parts)>=4,'repository is not approved')
        token=github_token('/'.join(parts[2:4]),self.environment)
        request=Request('https://api.github.com'+path,headers={'Authorization':'Bearer '+token,'Accept':'application/vnd.github+json','X-GitHub-Api-Version':'2022-11-28'})
        opener=build_opener(ProxyHandler({}),NoRedirect())
        try:response=opener.open(request,timeout=60)
        except HTTPError as response:
            if response.code==302:
                location=response.headers.get('Location');response.close()
                c.require(urlsplit(path).path.endswith('/zip'),'unexpected GitHub API redirect')
                return {'redirect':storage_redirect(location)}
            response.close();raise ValueError('actual GitHub metadata read failed')from None
        except OSError:
            raise ValueError('actual GitHub metadata read failed')from None
        try:
            with response:
                raw=response.read(c.MAX_META+1);c.require(len(raw)<=c.MAX_META)
            return json.loads(raw)
        except (OSError,ValueError):
            raise ValueError('actual GitHub metadata read failed')from None
    def public(self,url,limit):
        c.https(url)
        if self.public_override is not None:return self.public_override(url,limit)
        # This request is deliberately unauthenticated, including signed storage.
        try:
            with build_opener(ProxyHandler({}),NoRedirect()).open(Request(url,headers={'Accept-Encoding':'identity'}),timeout=120)as response:
                c.require(response.status==200 and response.headers.get('Content-Encoding','identity')=='identity')
                raw=response.read(limit+1);c.require(len(raw)<=limit,'metadata exceeded declared bound');return raw
        except OSError:
            raise ValueError('public metadata read failed; raw transport diagnostics suppressed')from None
    def read(self,ref,*,file_limit=c.MAX_META,zip_limit=MAX_ZIP):
        c.validate_ref(ref,file_limit);path=self.root/ref['sha256']
        if path.exists()and ref['kind']=='https':
            c.require(not path.is_symlink()and path.is_file()and path.stat().st_nlink==1)
            raw=path.read_bytes()
        elif ref['kind']=='https':raw=self.public(ref['url'],ref['size'])
        else:
            key=(ref['repository'],ref['artifact_id'],ref['run_id'],ref['attempt'],ref['name'])
            if key not in self.artifacts:
                base='/repos/'+ref['repository']+'/actions/artifacts/'+str(ref['artifact_id'])
                item=self.api(base)
                c.require(item.get('id')==ref['artifact_id']and item.get('name')==ref['name']and item.get('expired')is False
                    and item.get('workflow_run',{}).get('id')==ref['run_id']and type(item.get('size_in_bytes'))is int
                    and 0<item['size_in_bytes']<=zip_limit and isinstance(item.get('digest'),str)
                    and item['digest'].startswith('sha256:')and c.digest(item['digest'][7:]),'actual upstream artifact identity differs')
                # An attempt-specific API query binds the original attempt; no
                # caller/current-run identity is substituted for an upstream run.
                run=self.api('/repos/'+ref['repository']+'/actions/runs/'+str(ref['run_id'])+'/attempts/'+str(ref['attempt']))
                c.require(run.get('id')==ref['run_id']and run.get('run_attempt')==ref['attempt']
                    and run.get('head_sha')==item['workflow_run'].get('head_sha'),'artifact original attempt differs')
                url=storage_redirect(self.api(base+'/zip')['redirect'])
                body=self.public(url,item['size_in_bytes'])
                c.require(len(body)==item['size_in_bytes']and hashlib.sha256(body).hexdigest()==item['digest'][7:],'actual artifact ZIP bytes differ')
                self.artifacts[key]=body
            with zipfile.ZipFile(io.BytesIO(self.artifacts[key]))as archive:
                entries=archive.infolist();c.require(len(entries)<=4096 and sum(x.file_size for x in entries)<=zip_limit)
                names=set()
                for item in entries:
                    name=item.filename[:-1]if item.is_dir()else item.filename;c.relative(name)
                    c.require(item.filename not in names and not stat.S_ISLNK(item.external_attr>>16));names.add(item.filename)
                selected=archive.getinfo(ref['file']);c.require(not selected.is_dir()and selected.file_size==ref['size'])
                raw=archive.read(selected)
        c.require(isinstance(raw,bytes)and len(raw)==ref['size']and hashlib.sha256(raw).hexdigest()==ref['sha256'],'exact metadata ref bytes or size drifted')
        if not path.exists():
            with path.open('xb')as stream:stream.write(raw)
            path.chmod(0o600)
        return raw
    def local(self,ref):
        self.read(ref);return {'path':str(self.root/ref['sha256']),'sha256':ref['sha256']}
    def read_binary(self,ref):return self.read(ref,file_limit=256*1024**2,zip_limit=512*1024**2)
    def records(self,identity):
        c.validate_identity(identity)
        base='/repos/'+identity['repository']+'/actions/runs/'+str(identity['run_id'])+'/attempts/'+str(identity['attempt'])
        run=self.api(base);jobs=[];page=1
        while True:
            value=self.api(base+'/jobs?per_page=100&page='+str(page));rows=value.get('jobs')
            c.require(isinstance(rows,list)and len(jobs)+len(rows)<=500);jobs.extend(rows)
            if len(rows)<100:break
            page+=1
        return {'run':run,'jobs':jobs}


# Local verification keeps original relative paths and runs from a source
# checkout. These files are commitments, not remote execution-loader modules.
LOCAL_VERIFIER_FILE_LIMIT=8*1024**2


def _cnb_release_preparer():
    # Publishing tools also provide a top-level release module. Load this
    # checkout's preparer without replacing that module or changing import paths.
    spec=importlib.util.spec_from_file_location('rainbond_cnb_release_preparer',Path(__file__).resolve().with_name('release.py'))
    release=importlib.util.module_from_spec(spec);spec.loader.exec_module(release)
    return release


def online_verifier_files():
    release=_cnb_release_preparer()
    modules={'online.py','release.py','selectable_smoke.py','upstream_acceptance.py',
        'buildkit_repair.py','php_repair.py','noble_repair.py','noble_selection.py',
        'runtime_vendor.py','runtime_roles.py','console_os_metadata.py'}
    return frozenset(modules|set(release.PREPARER_FILES))


def bind_online_validator(raw_lock,legacy_validator):
    """Keep legacy validation while binding candidate gates to original lock bytes."""
    def validate(value):
        if value.get('online_readiness',{}).get('schema_version')==2:
            c.require(isinstance(raw_lock,bytes)and hashlib.sha256(raw_lock).hexdigest()==value.get('lock_sha256'),
                'candidate validation requires the original lock bytes and SHA256')
            lock=json.loads(raw_lock)
            c.require(isinstance(lock,dict)and lock.get('release')==value.get('release'),
                'original candidate lock release differs')
            import online,inventory,buildkit_proof
            # The existing candidate verifier imports its preparer lazily. Keep
            # that binding local to validation and restore the publisher on all exits.
            preparer=_cnb_release_preparer();missing=object()
            previous=sys.modules.get('release',missing)
            sys.modules['release']=preparer
            try:
                return online.verify_candidate(value,inventory,buildkit_proof,lock,hashlib.sha256(raw_lock).hexdigest())
            finally:
                if previous is missing:sys.modules.pop('release',None)
                else:sys.modules['release']=previous
        return legacy_validator(value)
    return validate


def verify_online_gates(request,resolver,online_validator,*,fresh=False):
    online_raw=resolver.read(request['online_manifest']);lock_raw=resolver.read(request['lock']);online=json.loads(online_raw)
    c.require(online.get('packages')==[]and online.get('lock_sha256')==hashlib.sha256(lock_raw).hexdigest()
        and online.get('snapshot')==request['intent']['snapshot']and online.get('release')==request['intent']['release'])
    c.require(bind_online_validator(lock_raw,online_validator)(online)is True,'original online native/security acceptance failed')
    gates=json.loads(resolver.read(request['online_gates']))
    c.exact(gates,('schema_version','kind','online_manifest_sha256','lock_sha256','producer','successful_jobs','producer_records'))
    c.require(gates['schema_version']==1 and gates['kind']=='rainbond-online-acceptance-gates'
        and gates['online_manifest_sha256']==request['online_manifest']['sha256']and gates['lock_sha256']==request['lock']['sha256'])
    original=json.loads(resolver.read(gates['producer_records']))
    c.validate_jobs(original,gates['producer'],gates['successful_jobs'])
    if fresh:c.validate_jobs(resolver.records(gates['producer']),gates['producer'],gates['successful_jobs'])
    return online_raw,lock_raw
