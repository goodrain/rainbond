import ast,copy,hashlib,json,posixpath,re,shlex,tempfile,unittest

import yaml
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import relay
import release
import relay_transport
from relay_loader_test import registered_preparers
from inventory_test import manifest

ROOT=Path(__file__).resolve().parents[2]


def _dotted(node):
    if isinstance(node,ast.Name):return node.id
    if isinstance(node,ast.Attribute):return _dotted(node.value)+'.'+node.attr
    raise AssertionError('unsupported workflow member expression')


def _js_statements(script):
    """Split top-level JS statements without evaluating workflow code."""
    result=[];part=[];depth=0;quote=None;escaped=False;i=0
    while i<len(script):
        char=script[i]
        if quote:
            part.append(char)
            if escaped:escaped=False
            elif char=='\\':escaped=True
            elif char==quote:quote=None
        elif script.startswith('//',i):
            end=script.find('\n',i);i=len(script)if end<0 else end;continue
        elif script.startswith('/*',i):
            end=script.find('*/',i+2);assert end>=0,'unterminated JS comment';i=end+2;continue
        elif char in("'",'"'):quote=char;part.append(char)
        elif char in '([{':depth+=1;part.append(char)
        elif char in ')]}':depth-=1;assert depth>=0,'unbalanced JS';part.append(char)
        elif char==';'and depth==0:
            if ''.join(part).strip():result.append(''.join(part).strip())
            part=[]
        else:part.append(char)
        i+=1
    assert quote is None and depth==0,'incomplete JS statement'
    if ''.join(part).strip():result.append(''.join(part).strip())
    return result


def _js_calls(script,environment,*,with_options=False):
    """Evaluate only literal argv/path expressions, never JS or Python calls."""
    child=object();paths=object();aliases={};env=dict(environment);calls=[]
    def value(node):
        if isinstance(node,ast.Constant):return node.value
        if isinstance(node,ast.Name):
            if node.id in('true','false','null'):return {'true':True,'false':False,'null':None}[node.id]
            assert node.id in aliases,'unknown workflow argv alias';return aliases[node.id]
        if isinstance(node,ast.Attribute):
            name=_dotted(node)
            if name=='process.env':return env
            if name.startswith('process.env.'):return env[name[len('process.env.'):]]
            if name=='process.execPath':return '/contract/node/bin/node'
            if isinstance(node.value,ast.Name)and aliases.get(node.value.id)is paths and node.attr=='delimiter':return ':'
        if isinstance(node,ast.List):return [value(item)for item in node.elts]
        if isinstance(node,ast.Dict):
            return {(key.id if isinstance(key,ast.Name)else value(key)):value(item)for key,item in zip(node.keys,node.values)}
        if isinstance(node,ast.BinOp)and isinstance(node.op,ast.Add):return value(node.left)+value(node.right)
        if isinstance(node,ast.Call)and isinstance(node.func,ast.Attribute)and isinstance(node.func.value,ast.Name):
            assert aliases.get(node.func.value.id)is paths and not node.keywords,'unsupported workflow argv call'
            args=[value(item)for item in node.args];assert all(isinstance(item,str)for item in args)
            if node.func.attr=='join':return posixpath.join(*args)
            if node.func.attr=='dirname'and len(args)==1:return posixpath.dirname(args[0])
        raise AssertionError('unsupported workflow argv expression')
    for statement in _js_statements(script):
        declaration=statement.startswith(('const ','let '))
        if declaration:statement=statement.split(' ',1)[1]
        try:tree=ast.parse(statement)
        except SyntaxError:raise AssertionError('unsupported workflow runtime contract')from None
        assert len(tree.body)==1
        node=tree.body[0]
        if declaration:
            assert isinstance(node,ast.Assign)and len(node.targets)==1 and isinstance(node.targets[0],ast.Name)
            expression=node.value
            if isinstance(expression,ast.Call)and isinstance(expression.func,ast.Name)and expression.func.id=='require':
                assert len(expression.args)==1 and not expression.keywords
                module=value(expression.args[0]);assert module in('node:path','node:child_process')
                aliases[node.targets[0].id]=paths if module=='node:path'else child
            else:aliases[node.targets[0].id]=value(expression)
        elif isinstance(node,ast.Assign):
            assert len(node.targets)==1 and _dotted(node.targets[0])=='process.env.PATH','unexpected workflow assignment'
            env['PATH']=value(node.value)
        else:
            assert isinstance(node,ast.Expr)and isinstance(node.value,ast.Call),'relay invocation must execute at top level'
            call=node.value
            assert isinstance(call.func,ast.Attribute)and isinstance(call.func.value,ast.Name)
            assert aliases.get(call.func.value.id)is child and call.func.attr=='execFileSync'
            assert len(call.args)==3 and not call.keywords
            executable,argv,options=[value(arg)for arg in call.args]
            assert isinstance(executable,str)and isinstance(argv,list)and all(isinstance(arg,str)for arg in argv)
            assert options.get('env')is env and options.get('stdio')=='inherit'and not options.get('shell',False)
            assert type(options.get('timeout'))is int and 0<options['timeout']<=21600000
            calls.append((executable,argv,options)if with_options else(executable,argv))
    return calls


def _options(argv):
    assert len(argv)%2==0,'expected explicit option/value argv pairs'
    result={}
    for key,item in zip(argv[::2],argv[1::2]):
        assert key.startswith('--'),'unexpected positional relay argument'
        result.setdefault(key,[]).append(item)
    return result


def _steps(workflow):
    return [step for job in workflow['jobs'].values()for step in job.get('steps',[])]


class ProductionRelayWorkflowTests(unittest.TestCase):
    def _documents(self):
        return tuple(yaml.safe_load((ROOT/'.github/workflows'/name).read_text())for name in('cnb-package.yml','prepare-cnb-release.yml'))

    def _lease(self,runner_source=None,server_source=None):
        runner=ast.parse(runner_source if runner_source is not None else(ROOT/'hack/cnb-release/relay.py').read_text())
        package=next(node for node in runner.body if isinstance(node,ast.FunctionDef)and node.name=='_package')
        session=next((node for node in ast.walk(package)if isinstance(node,ast.With)and any(isinstance(item.context_expr,ast.Call)and isinstance(item.context_expr.func,ast.Attribute)and item.context_expr.func.attr=='Session'for item in node.items)),None)
        self.assertIsNotNone(session,'server operations must remain inside the same Session')
        operations=lambda root:[node for node in ast.walk(root)if isinstance(node,ast.Call)and isinstance(node.func,ast.Attribute)and isinstance(node.func.value,ast.Name)and node.func.value.id=='session'and node.func.attr=='request']
        self.assertEqual(set(map(id,operations(package))),set(map(id,operations(session))))
        self.assertTrue({'plan','reserve','client-gate','complete'}.issubset({node.args[0].value for node in operations(session)if node.args and isinstance(node.args[0],ast.Constant)}))
        self.assertTrue(any(isinstance(node,ast.Call)and isinstance(node.func,ast.Name)and node.func.id=='handoff'for node in ast.walk(session)))
        server=ast.parse(server_source if server_source is not None else(ROOT/'hack/cnb-release/relay_server.py').read_text())
        serve=next(node for node in server.body if isinstance(node,ast.FunctionDef)and node.name=='serve')
        lease=next((node for node in ast.walk(serve)if isinstance(node,ast.With)and any(isinstance(item.context_expr,ast.Call)and _dotted(item.context_expr.func)=='server_archive.pack_lock'for item in node.items)),None)
        self.assertIsNotNone(lease,'COMMON server lease must surround the transaction')
        transactions=lambda root:[node for node in ast.walk(root)if isinstance(node,ast.Call)and isinstance(node.func,ast.Attribute)and isinstance(node.func.value,ast.Name)and node.func.value.id=='transaction'and node.func.attr in('plan','preflight','complete')]
        self.assertEqual(set(map(id,transactions(serve))),set(map(id,transactions(lease))))
        self.assertTrue({'plan','preflight','complete'}.issubset({node.func.attr for node in transactions(lease)}))

    def _no_fallback(self,package,prepare):
        for step in _steps(package)+_steps(prepare):
            program=step.get('run','')+'\n'+step.get('with',{}).get('script','')
            self.assertNotRegex(program,r'\b(?:release|remote_storage|storage)\s*\.\s*(?:upload_verified|upload|publish)\s*\(')
            self.assertNotRegex(program,r'\b(?:inventory|oci_archive|server_archive)\s*\.\s*(?:archive|archive_dependencies|bundle_resources|create_archive)\s*\(')
            self.assertNotRegex(program,r'config\s+-i\s+[\"\']?\$')
            commands=[]
            if 'execFileSync' in step.get('with',{}).get('script',''):
                env={**step.get('env',{}),'RUNNER_TEMP':'/contract/tmp','GITHUB_WORKSPACE':'/contract/workspace','PATH':'/contract/bin'}
                commands+=_js_calls(step['with']['script'],env)
            for line in step.get('run','').splitlines():
                try:
                    lexer=shlex.shlex(line,posix=True,punctuation_chars=';&|');lexer.whitespace_split=True
                    parts=list(lexer)
                except ValueError:continue
                segment=[]
                for token in [*parts,';']:
                    if token and all(char in ';&|'for char in token):
                        while segment and segment[0]in('if','then','else','elif','fi','do','done'):segment.pop(0)
                        if segment:commands.append((segment[0],segment[1:]))
                        segment=[]
                    else:segment.append(token)
            for executable,argv in commands:
                name=posixpath.basename(executable)
                if name=='tosutil'or'TOSUTIL'in name:self.assertFalse(set(argv)&{'cp','mv','sync','put','upload','config'},'runner TOS write/config fallback')
                if name=='tar':self.assertFalse(any(arg=='--create'or(arg.startswith('-')and not arg.startswith('--')and'c'in arg)for arg in argv),'runner archive fallback')
                if name.startswith('python')and len(argv)>=2:
                    script=posixpath.basename(argv[0]);command=argv[1]
                    if script=='hosted.py':self.assertNotIn(command,('package','resources'))
                    if script=='release.py':self.assertNotIn(command,('package','publish','upload','archive','archive-images'))

    def _contract(self,package,prepare):
        steps=package['jobs']['package']['steps']
        matches=[(index,step)for index,step in enumerate(steps)if 'relay.py'in step.get('with',{}).get('script','')]
        self.assertEqual(len(matches),1,'missing or ambiguous executable relay Action')
        index,action=matches[0]
        self.assertEqual(action.get('uses'),'actions/github-script@60a0d83039c74a4aee543508d2ffcb1c3799cdea9')
        self.assertNotIn('if',action);self.assertFalse(action.get('continue-on-error',False))
        bundles=[(i,step['with'])for i,step in enumerate(steps)if step.get('with',{}).get('repository')=='actions/upload-artifact']
        self.assertEqual(len(bundles),1);bundle_index,bundle=bundles[0];self.assertLess(bundle_index,index)
        self.assertEqual(bundle['ref'],'ea165f8d65b6e75b540449e92b4886f43607fa02')
        self.assertEqual(bundle['path'],'.cnb-upload-artifact');self.assertIs(bundle['persist-credentials'],False)
        self.assertRegex(action['env']['KIND'],r"^\$\{\{\s*inputs\.delivery\s*==\s*(['\"])online\1\s*&&\s*(['\"])resources\2\s*\|\|\s*inputs\.kind\s*\}\}$")
        self.assertEqual(action['env']['ARCHITECTURE'],'${{ inputs.architecture }}')
        for delivery,kind,architecture in(('online','dependencies','amd64'),('online','dependencies','arm64'),('offline','dependencies','amd64'),('offline','dependencies','arm64'),('offline','images','all')):
            env={**action['env'],'KIND':'resources'if delivery=='online'else kind,'ARCHITECTURE':architecture,
                 'RUNNER_TEMP':'/contract/tmp','GITHUB_WORKSPACE':'/contract/workspace','PATH':'/contract/bin'}
            calls=_js_calls(action['with']['script'],env);self.assertEqual(len(calls),1)
            executable,argv=calls[0];self.assertEqual(executable,'python3');self.assertEqual(argv[:2],['hack/cnb-release/relay.py','package'])
            options=_options(argv[2:]);self.assertEqual(options['--kind'],[env['KIND']]);self.assertEqual(options['--architecture'],[architecture])
            self.assertEqual(options['--artifact-upload-action'],['/contract/workspace/.cnb-upload-artifact/dist/upload/index.js'])
            for name,path in(('--lock','lock.json'),('--manifest','base-manifest.json'),('--tosutil','tosutil'),('--output','part.json')):
                self.assertEqual(options[name],['/contract/tmp/'+path])
        final_steps=prepare['jobs']['finalize']['steps']
        metadata=[(i,step)for i,step in enumerate(final_steps)if 'relay.py'in step.get('with',{}).get('script','')]
        self.assertEqual(len(metadata),1,'metadata must use the fixed JS runtime, not a shell fallback')
        meta_index,meta=metadata[0]
        self.assertEqual(meta['uses'],'actions/github-script@60a0d83039c74a4aee543508d2ffcb1c3799cdea9')
        self.assertEqual(meta.get('if'),"inputs.delivery == 'offline'");self.assertEqual(meta['timeout-minutes'],45)
        self.assertNotIn('run',meta);self.assertFalse(meta.get('continue-on-error',False))
        self.assertFalse(any(re.search(r'\brelay[.]py\s+metadata\b',step.get('run',''))for step in final_steps))
        meta_bundles=[(i,step)for i,step in enumerate(final_steps)if step.get('with',{}).get('repository')=='actions/upload-artifact']
        self.assertEqual(len(meta_bundles),1);meta_bundle_index,meta_bundle=meta_bundles[0];self.assertLess(meta_bundle_index,meta_index)
        self.assertEqual(meta_bundle.get('if'),"inputs.delivery == 'offline'")
        self.assertEqual(meta_bundle['with'],dict(repository='actions/upload-artifact',ref='ea165f8d65b6e75b540449e92b4886f43607fa02',path='.cnb-upload-artifact',**{'persist-credentials':False}))
        meta_env={**meta['env'],'RUNNER_TEMP':'/contract/tmp','GITHUB_WORKSPACE':'/contract/workspace','PATH':'/contract/bin'}
        meta_calls=_js_calls(meta['with']['script'],meta_env,with_options=True);self.assertEqual(len(meta_calls),1)
        executable,argv,execution=meta_calls[0]
        self.assertEqual(executable,'python3');self.assertEqual(argv[:2],['hack/cnb-release/relay.py','metadata'])
        self.assertEqual(execution.get('cwd'),'/contract/workspace/rainbond');self.assertEqual(execution['timeout'],2520000)
        self.assertTrue(execution['env']['PATH'].startswith('/contract/node/bin:'))
        expected_meta={'--lock':['hack/cnb-release/lock.json'],'--manifest':['hack/cnb-release/cnb-release.json'],
            '--kind':['metadata'],'--architecture':['all'],'--repo':['.'],'--console':['../console'],
            '--work-dir':['/contract/tmp/cnb-server-ready'],'--output':['/contract/tmp/cnb-server-ready-upload.json'],
            '--tos-prefix':[meta['env']['TOS_PREFIX']],'--tosutil':['/contract/tmp/tosutil'],
            '--artifact-upload-action':['/contract/workspace/.cnb-upload-artifact/dist/upload/index.js'],
            '--handoff-max-artifacts':['2'],'--handoff-timeout-seconds':['2400']}
        self.assertEqual(_options(argv[2:]),expected_meta)
        tos={'TOS_ACCESS_KEY':'${{ secrets.CNB_TOS_ACCESS_KEY }}','TOS_SECRET_KEY':'${{ secrets.CNB_TOS_SECRET_KEY }}',
             'TOS_ENDPOINT':'${{ vars.CNB_TOS_ENDPOINT }}','TOS_REGION':'${{ vars.CNB_TOS_REGION }}','TOS_PREFIX':'${{ vars.CNB_TOS_PREFIX }}',
             'TOSUTIL_URL':'${{ vars.TOSUTIL_URL }}','TOSUTIL_SHA256':'${{ vars.TOSUTIL_SHA256 }}'}
        for step in(action,meta):
            self.assertEqual(step['env']['GH_TOKEN'],'${{ github.token }}')
            for field in('HOST','PORT','USER','PASSWORD','HOST_KEY'):
                self.assertEqual(step['env']['CNB_TRANSFER_SSH_'+field],'${{ secrets.CNB_TRANSFER_SSH_'+field+' }}')
            for name,expected in tos.items():self.assertEqual(step['env'][name],expected)
        for private in('GH_TOKEN','TOS_ACCESS_KEY','TOS_SECRET_KEY','CNB_TRANSFER_SSH_PASSWORD'):
            self.assertNotIn(meta['env'][private],argv,'credentials must remain in the runner environment')
        evidence=[(i,step)for i,step in enumerate(final_steps)if step.get('with',{}).get('name','').startswith('cnb-offline-metadata-proof-')]
        self.assertEqual(len(evidence),1);proof_index,proof=evidence[0];self.assertGreater(proof_index,meta_index)
        self.assertEqual(proof['uses'],'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02')
        self.assertEqual(proof['if'],"always() && inputs.delivery == 'offline'")
        self.assertEqual(set(proof['with']['path'].splitlines()),{
            '${{ runner.temp }}/cnb-server-ready-upload.json',
            '${{ runner.temp }}/cnb-server-ready/tools/tosutil/source.json',
            '${{ runner.temp }}/cnb-server-ready/tools/tosutil/transfer.json',
            '${{ runner.temp }}/cnb-server-ready/tools/tosutil/receipt.json',
            '${{ runner.temp }}/cnb-server-ready/handoff-receipts/*.json'})
        condition=prepare['jobs']['timing-summary']['if'].strip()
        if condition.startswith('${{')and condition.endswith('}}'):condition=condition[3:-2].strip()
        self.assertEqual(condition,'always()')
        self._no_fallback(package,prepare);self._lease()

    def test_normal_carriers_and_final_ready_metadata_route_server_without_gha_tos_config_or_pack(self):
        self._contract(*self._documents())

    def test_workflow_contract_rejects_transport_and_lease_regressions(self):
        package,prepare=self._documents()
        self._contract(package,prepare)
        reformatted=copy.deepcopy(package)
        for step in _steps(reformatted):
            if 'relay.py'in step.get('with',{}).get('script',''):step['with']['script']=step['with']['script'].replace("'",'\"')
        self._contract(reformatted,prepare)
        for mutation in('action','bundle','kind','argv','artifact','dead-code','fallback','shell-tos','shell-archive','secret','timing','metadata','metadata-input'):
            changed_package,changed_prepare=copy.deepcopy((package,prepare));changed_steps=changed_package['jobs']['package']['steps']
            changed_action=next(step for step in changed_steps if 'relay.py'in step.get('with',{}).get('script',''))
            if mutation=='action':changed_action['uses']='actions/github-script@main'
            elif mutation=='bundle':next(step for step in changed_steps if step.get('with',{}).get('repository')=='actions/upload-artifact')['with']['ref']='v4'
            elif mutation=='kind':changed_action['env']['KIND']="${{ inputs.delivery == 'online' && 'dependencies' || inputs.kind }}"
            elif mutation=='argv':changed_action['with']['script']=changed_action['with']['script'].replace('process.env.KIND',"'dependencies'")
            elif mutation=='artifact':changed_action['with']['script']=changed_action['with']['script'].replace("'--artifact-upload-action'","'--unused-artifact-action'")
            elif mutation=='dead-code':changed_action['with']['script']='if (false) { '+changed_action['with']['script']+' }'
            elif mutation=='fallback':changed_steps.append({'run':'python3 -c "release.upload_verified()"'})
            elif mutation=='shell-tos':changed_steps.append({'run':'if [ -f public-file ]; then \"$RUNNER_TEMP/tosutil\" cp public-file tos://public-test/cnb/file; fi'})
            elif mutation=='shell-archive':changed_steps.append({'run':'tar -czf public-package.tar.gz public-input'})
            elif mutation=='secret':del changed_action['env']['CNB_TRANSFER_SSH_HOST_KEY']
            elif mutation=='timing':changed_prepare['jobs']['timing-summary']['if']='success()'
            elif mutation=='metadata-input':
                for step in _steps(changed_prepare):
                    for key in('run',):
                        if 'relay.py metadata'in step.get(key,''):step[key]=step[key].replace('--manifest','--missing-manifest')
                    if 'relay.py'in step.get('with',{}).get('script',''):step['with']['script']=step['with']['script'].replace('--manifest','--missing-manifest')
            elif mutation=='metadata':
                for step in _steps(changed_prepare):
                    if 'relay.py metadata'in step.get('run',''):step['run']=step['run'].replace('relay.py metadata','hosted.py package')
                    if 'relay.py'in step.get('with',{}).get('script',''):step['with']['script']=step['with']['script'].replace('relay.py','hosted.py')
            with self.subTest(mutation=mutation),self.assertRaises((AssertionError,KeyError)):
                self._contract(changed_package,changed_prepare)
        source=(ROOT/'hack/cnb-release/relay.py').read_text()
        with self.assertRaises(AssertionError):self._lease(runner_source=re.sub(r'relay_transport\s*\.\s*Session\s*\(', 'not_a_session(',source))
        server=(ROOT/'hack/cnb-release/relay_server.py').read_text()
        with self.assertRaises(AssertionError):self._lease(server_source=re.sub(r'server_archive\s*\.\s*pack_lock\s*\(', 'not_a_lease(',server))

    def test_metadata_v3_contract_rejects_missing_runtime_or_budget_and_unsafe_proof(self):
        package,prepare=self._documents();self._contract(package,prepare)
        for mutation in('missing-uploader','missing-cwd','quota','deadline','process-timeout','offline','bundle','grant','ssh','tos','proof'):
            changed=copy.deepcopy(prepare);steps=changed['jobs']['finalize']['steps']
            meta=next(step for step in steps if 'relay.py'in step.get('with',{}).get('script',''))
            script=meta['with']['script']
            if mutation=='missing-uploader':meta['with']['script']=script.replace('--artifact-upload-action','--unused-action')
            elif mutation=='missing-cwd':meta['with']['script']=script.replace("cwd: path.join(process.env.GITHUB_WORKSPACE, 'rainbond'), ",'')
            elif mutation=='quota':meta['with']['script']=script.replace("'--handoff-max-artifacts', '2'","'--handoff-max-artifacts', '64'")
            elif mutation=='deadline':meta['with']['script']=script.replace("'--handoff-timeout-seconds', '2400'","'--handoff-timeout-seconds', '21600'")
            elif mutation=='process-timeout':meta['with']['script']=script.replace('timeout: 2520000','timeout: 21600000')
            elif mutation=='offline':meta['if']="inputs.delivery == 'online'"
            elif mutation=='bundle':next(step for step in steps if step.get('with',{}).get('repository')=='actions/upload-artifact')['with']['ref']='v4'
            elif mutation=='grant':meta['with']['script']=script.replace('env: process.env','env: {}')
            elif mutation=='ssh':del meta['env']['CNB_TRANSFER_SSH_HOST_KEY']
            elif mutation=='tos':meta['env']['TOS_SECRET_KEY']='${{ secrets.UNDECLARED_KEY }}'
            elif mutation=='proof':next(step for step in steps if step.get('with',{}).get('name','').startswith('cnb-offline-metadata-proof-'))['with']['path']+='\n${{ runner.temp }}/cnb-server-ready/**'
            self.assertNotEqual(changed,prepare,'mutation must affect actual F metadata bytes')
            with self.subTest(mutation=mutation),self.assertRaises((AssertionError,KeyError)):self._contract(package,changed)

    def test_every_transitive_server_helper_is_in_new_exact_lock_fingerprint(self):
        required={'ssh_auth.py','ssh_receiver.py','ssh_chunks.py','ssh_transfer.py','namespace.py','remote_storage.py','server_archive.py',
            'server_resources.py','server_driver.py','server_images.py','server_metadata.py','server_oci.py','registry_metadata.py',
            'previous_ready.py','client_config.py','relay_transport.py','relay_server.py','relay.py','phase_log.py','workflow_timing.py'}
        required.update(relay_transport.SOURCE_FILES)
        with registered_preparers():
            self.assertTrue(required.issubset(release.PREPARER_FILES))
            mapping=release.preparer_hashes();self.assertEqual(set(mapping),set(release.PREPARER_FILES))
            for name in relay_transport.SOURCE_FILES:
                incomplete=dict(mapping);incomplete.pop(name)
                with self.subTest(name=name),self.assertRaises(ValueError):release.verify_preparers(incomplete)
    def test_full_original_metadata_gate_runs_before_any_bootstrap_or_server_session(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();lock=root/'lock';lock.write_bytes(b'{}\n');value=manifest();value.update(lock_sha256=hashlib.sha256(lock.read_bytes()).hexdigest(),release='v0.0.1-release',snapshot='1'*16)
            path=root/'manifest';path.write_text(json.dumps(value));args=SimpleNamespace(kind='metadata',architecture='all',manifest=path,lock=lock,repo=root,console=None,work_dir=root/'work',output=root/'result',tos_prefix='tos://public-test/cnb',mirrors=[],tosutil=None,previous_manifest=None,previous_lock=None)
            with patch.object(release,'verify_prepared',side_effect=ValueError('full native source gate rejected')),patch.object(relay.ssh_transfer,'transfer')as send,patch.object(relay.relay_transport,'Session')as session,self.assertRaises(ValueError):
                relay.package(args,{'GITHUB_RUN_ATTEMPT':'1'})
            send.assert_not_called();session.assert_not_called();self.assertFalse((root/'work').exists())
