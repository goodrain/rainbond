"""Portable public metadata fixture; never used by production code."""
import platform_test_bundle as bundle

def sdk_archive():
    return {'provider':'gitee','origin_commit':None,'origin_url':'https://gitee.com/zhangsetsail/appstore-sdk-python/repository/archive/python3.tar.gz',
            'archive_sha256':'e559a63078ec4837e5a85cec9ddd771f764a9fa746ef4ce7fde1ca08b3bf8dd2','archive_bytes':480415}

def contract():
    snapshot='6d76cd1fd77dcac7';tag='dev-cnb-'+snapshot+'-4712.1'
    images={name:{'image':'docker.io/rainbond/'+name+':'+tag+'@sha256:'+'a'*64,
                  'children':{arch:'docker.io/rainbond/'+name+':'+tag+'-'+arch+'@sha256:'+digit*64 for arch,digit in [('amd64','b'),('arm64','c')]},'source_commit':'d'*40}for name in bundle.FRESH}
    cnb_images={role:'docker.io/rainbond/'+role+':test@sha256:'+'e'*64 for role in ('builder','run','php_builder','php_run','buildkit')}
    worker={name:'1'*64 for name in bundle.buildkit_proof.WORKER_FILES};kind='docker.io/kindest/node:v1.30.4@sha256:'+'2'*64
    cnb={'schema_version':1,'release':'v0.0.0-release','snapshot':snapshot,'smoke_architectures':['amd64','arm64'],
         'images':cnb_images,'image_architectures':{role:(['amd64']if role=='php_builder'else['amd64','arm64'])for role in cnb_images},
         'worker_sha256':worker,'buildkit':{'image':cnb_images['buildkit'],'kind_image':kind},
         'buildkit_smoke':{arch:{'schema_version':1,'image':cnb_images['buildkit'],'kind_image':kind,'architecture':arch,'worker_sha256':worker,
                         'checks':dict.fromkeys(bundle.buildkit_proof.CHECKS,True),'kernel':'test-observed-kernel','cgroup':'test-observed-cgroup'}for arch in bundle.ARCHES},
         'packages':[{'kind':kind,'architecture':arch,'name':'cnb-'+kind+'-'+arch+'.tar.gz','sha256':'f'*64}for kind,arch in [('dependencies','amd64'),('dependencies','arm64'),('images','all')]]}
    published={'schema_version':1,'test_only':True,'tag':tag,'cnb_snapshot':snapshot,'cnb_manifest_sha256':'3'*64,'images':images,'sources':{repo:'d'*40 for repo in ('rainbond','rainbond-console','rainbond-ui','rainbond-operator','rainbond-chart','appstore-sdk-python')}}
    published['sources']['appstore-sdk-python']=sdk_archive()
    return published,cnb
