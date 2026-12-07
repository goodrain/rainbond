import copy,hashlib,json,subprocess,tempfile,unittest,os
from pathlib import Path
import roi_authority as a


class AuthorityTests(unittest.TestCase):
    def test_synthetic_packager_and_chart_fixture_cover_baseline_selection(self):
        source=Path(__file__).parent/'fixtures/offline/roi-packager.sh'
        raw=source.read_bytes();rows=a.packager_images(raw,'v6.10.1-release')
        baseline={k:v for k,v in rows.items()if k not in a.ROLES}
        self.assertEqual(len(baseline),11)
        # The synthetic chart version overrides the synthetic packager value.
        chart={'schema_version':1,'kind':'actual-helm-image-inventory','actual_helm_sdk_render':True,
               'rendered_manifests_sha256':'a'*64,'images':[baseline['apisix-ingress-controller'].replace(':v1.8.4',':actual-chart-version')]}
        selected=a.select_baseline(rows,chart)
        self.assertTrue(selected['apisix-ingress-controller']['reference'].endswith(':actual-chart-version'))
        self.assertEqual(selected['apisix-ingress-controller']['authority'],'actual-chart')
        self.assertEqual(selected['alpine']['authority'],'original-roi-packager')
        self.assertEqual(hashlib.sha256(raw).hexdigest(),a.sha(raw))

    def test_source_command_injection_ambiguous_chart_and_incomplete_plan_fail(self):
        for raw in (b'images=(\n "$(curl example.invalid)"\n)',b'images=(\n "$UNBOUND/a:v1"\n)'):
            with self.assertRaises(ValueError):a.packager_images(raw,'v6.10.1-release')
        rows={'baseline': 'docker.io/example/baseline:v1'}
        chart={'schema_version':1,'kind':'actual-helm-image-inventory','actual_helm_sdk_render':True,'rendered_manifests_sha256':'a'*64,
               'images':['docker.io/a/baseline:v2','docker.io/b/baseline:v3']}
        with self.assertRaises(ValueError):a.select_baseline(rows,chart,expected_count=1)

    def test_actual_go_sdk_plan_and_helm_inventory_are_used_and_bound(self):
        root=Path(__file__).resolve().parents[1]
        checker=Path(os.environ.get('OFFLINE_TEST_VERIFY_CNB',str(root/'verify-cnb')))
        renderer=Path(os.environ.get('OFFLINE_TEST_RENDER_CHECK',str(root/'render-check')))
        if not checker.is_file() or not renderer.is_file():
            if os.environ.get('OFFLINE_TEST_VERIFY_CNB') or os.environ.get('OFFLINE_TEST_RENDER_CHECK'):
                self.fail('configured native SDK/Helm helper is missing')
            self.skipTest('native helper integration requires OFFLINE_TEST_VERIFY_CNB and OFFLINE_TEST_RENDER_CHECK; actual continuation builds both')
        with tempfile.TemporaryDirectory()as d:
            work=Path(d);config={'schema_version':1,'kind':'rainbond-offline-selection-config','rke2_version':'v1.31.6+rke2r1','rainbond_version':'v6.10.1-release','cni':'canal','nfs_storage_class':True,'mysql':True}
            c=work/'selection.json';c.write_bytes(a.canonical(config))
            plans=a.sdk_plans({'path':str(checker),'sha256':a.file_sha(checker)}, {'path':str(c),'sha256':a.file_sha(c)},work)
            for arch,plan in plans.items():
                binary=next(r for r in plan if r['Name']=='rke2.linux-'+arch+'.tar.gz')
                self.assertEqual(binary['Version'],config['rke2_version'])
            chart=work/'chart';(chart/'templates').mkdir(parents=True)
            (chart/'Chart.yaml').write_text('apiVersion: v2\nname: fixture\nversion: 1.0.0\n')
            (chart/'templates/images.yaml').write_text('apiVersion: v1\nkind: Pod\nspec:\n  containers:\n  - name: first\n    image: docker.io/example/from-chart:v2\n---\napiVersion: v1\nkind: Pod\nspec:\n  initContainers:\n  - name: second\n    image: docker.io/example/second-chart:v3\n')
            result=a.helm_inventory(renderer,chart,config['rainbond_version'],work)
            self.assertEqual(result['images'],['docker.io/example/from-chart:v2','docker.io/example/second-chart:v3'])


if __name__=='__main__':unittest.main()
