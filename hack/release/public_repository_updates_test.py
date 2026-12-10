"""Real local Git retries for approved Chart and upgrade feed publication."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import public_repository_updates as updates


class PublicRepositoryUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name).resolve()
        self.repo=self.root/'checkout';self.repo.mkdir()
        self.git('init','-b','main')
        self.git('config','user.name','Fixture Reviewer')
        self.git('config','user.email','reviewer@example.invalid')
        self.git('config','commit.gpgsign','false')
        self.write('Chart.yaml','name: rainbond\nversion: 6.12.0\n')
        self.write('values.yaml','installVersion: v6.12.0-release\n')
        self.write('README.md','original user content\n')
        self.write(updates.FEED,'[]\n')
        self.git('add','.')
        self.git('commit','-m','chore: initial fixture')
        self.accepted=self.git('rev-parse','HEAD').strip()

    def git(self,*args):
        result=subprocess.run(['git','-C',str(self.repo),*args],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        return result.stdout

    def write(self,name,text):
        path=self.repo/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text)

    def chart_patch(self,files=None):
        files=files or{'Chart.yaml':'name: rainbond\nversion: 6.13.0\n','values.yaml':'installVersion: v6.13.0-release\n'}
        before={name:(self.repo/name).read_bytes()for name in files}
        for name,text in files.items():self.write(name,text)
        path=self.root/'chart.patch';path.write_text(self.git('diff','--binary'))
        for name,raw in before.items():(self.repo/name).write_bytes(raw)
        return path

    def feed_inputs(self):
        target=self.root/'approved-feed.json';target.write_bytes(b'[{"version":"v6.13.0-release"}]\n')
        value={'schema_version':1,'kind':'rainbond-release-entrypoints','ready':True,'test_only':False,
               'feed_base_sha256':hashlib.sha256((self.repo/updates.FEED).read_bytes()).hexdigest(),
               'files':{'upgrade-versions.json':{'sha256':hashlib.sha256(target.read_bytes()).hexdigest(),'size':target.stat().st_size}}}
        manifest=self.root/'entrypoints.json';manifest.write_text(json.dumps(value))
        return target,manifest

    # capability_id: rainbond.release.idempotent-public-repository-updates
    def test_chart_retry_reuses_the_exact_approved_tree_and_signed_off_commit(self):
        patch=self.chart_patch();sha=updates.chart(self.repo,self.accepted,patch)
        self.assertEqual(sha,self.git('rev-parse','HEAD').strip())
        self.assertEqual(updates.chart(self.repo,self.accepted,patch),sha)
        self.assertEqual(set(self.git('diff-tree','--no-commit-id','--name-only','-r','HEAD').splitlines()),{'Chart.yaml','values.yaml'})
        self.assertIn('Signed-off-by: Fixture Reviewer <reviewer@example.invalid>',self.git('log','-1','--format=%B'))
        self.assertEqual(self.git('status','--porcelain'),'')
        self.git('commit','--allow-empty','-m','chore: equivalent signed commit')
        equivalent=self.git('rev-parse','HEAD').strip()
        self.assertEqual(updates.chart(self.repo,self.accepted,patch),equivalent)

    def test_chart_empty_patch_accepts_only_the_original_tree(self):
        patch=self.root/'empty.patch';patch.write_bytes(b'')
        self.git('commit','--allow-empty','-m','chore: equivalent original tree')
        self.assertEqual(updates.chart(self.repo,self.accepted,patch),self.git('rev-parse','HEAD').strip())
        self.write('README.md','unreviewed main change\n');self.git('add','README.md');self.git('commit','-m','docs: newer main')
        with self.assertRaises(ValueError):updates.chart(self.repo,self.accepted,patch)

    def test_chart_rejects_newer_or_conflicting_trees_and_unapproved_patch_paths(self):
        patch=self.chart_patch()
        self.write('README.md','unrelated newer main\n');self.git('add','README.md');self.git('commit','-m','docs: newer main')
        before=self.git('rev-parse','HEAD').strip()
        with self.assertRaises(ValueError):updates.chart(self.repo,self.accepted,patch)
        self.assertEqual(self.git('rev-parse','HEAD').strip(),before)
        self.assertEqual((self.repo/'Chart.yaml').read_text(),'name: rainbond\nversion: 6.12.0\n')
        forbidden=self.chart_patch({'README.md':'unapproved patch\n'})
        with self.assertRaises(ValueError):updates.chart(self.repo,before,forbidden)
        self.assertEqual(self.git('status','--porcelain'),'')

    def test_chart_rejects_dirty_checkout_without_committing_other_files(self):
        patch=self.chart_patch();self.write('README.md','local user changes\n');self.git('add','README.md')
        with self.assertRaises(ValueError):updates.chart(self.repo,self.accepted,patch)
        self.assertEqual(self.git('rev-parse','HEAD').strip(),self.accepted)
        self.assertEqual((self.repo/'README.md').read_text(),'local user changes\n')

    def test_chart_rejects_a_conflicting_chart_release_without_reverting_it(self):
        patch=self.chart_patch();self.write('Chart.yaml','name: rainbond\nversion: 6.14.0\n')
        self.git('add','Chart.yaml');self.git('commit','-m','chore: another chart release')
        before=self.git('rev-parse','HEAD').strip()
        with self.assertRaises(ValueError):updates.chart(self.repo,self.accepted,patch)
        self.assertEqual(self.git('rev-parse','HEAD').strip(),before)
        self.assertIn('6.14.0',(self.repo/'Chart.yaml').read_text())

    def test_chart_rejects_mode_changes_and_deletion_before_worktree_mutation(self):
        original=self.root/'chart.patch'
        for operation in ('mode','delete'):
            with self.subTest(operation=operation):
                path=self.repo/'Chart.yaml';raw=path.read_bytes()
                if operation=='mode':path.chmod(0o755)
                else:path.unlink()
                original.write_text(self.git('diff','--binary'))
                path.write_bytes(raw);path.chmod(0o644)
                with self.assertRaises(ValueError):updates.chart(self.repo,self.accepted,original)
                self.assertEqual(self.git('status','--porcelain'),'')

    def test_feed_retry_is_noop_and_preserves_unrelated_new_main_content(self):
        target,manifest=self.feed_inputs()
        self.write('README.md','concurrent committed content\n');self.git('add','README.md');self.git('commit','-m','docs: retain new main')
        sha=updates.feed(self.repo,target,manifest)
        self.assertEqual(sha,self.git('rev-parse','HEAD').strip())
        self.assertEqual(self.git('diff-tree','--no-commit-id','--name-only','-r','HEAD').strip(),updates.FEED)
        self.assertEqual((self.repo/'README.md').read_text(),'concurrent committed content\n')
        self.assertEqual((self.repo/updates.FEED).read_bytes(),target.read_bytes())
        self.assertEqual(updates.feed(self.repo,target,manifest),'unchanged')
        self.assertEqual(self.git('rev-parse','HEAD').strip(),sha)

    def test_feed_rejects_concurrent_feed_changes_or_modified_approved_target(self):
        target,manifest=self.feed_inputs()
        self.write(updates.FEED,'[{"version":"another-release"}]\n');self.git('add',updates.FEED);self.git('commit','-m','chore: another release feed')
        before=self.git('rev-parse','HEAD').strip()
        with self.assertRaises(ValueError):updates.feed(self.repo,target,manifest)
        self.assertEqual(self.git('rev-parse','HEAD').strip(),before)
        target.write_bytes(b'forged target\n')
        with self.assertRaises(ValueError):updates.feed(self.repo,target,manifest)

    def test_cli_only_prints_the_result_and_never_pushes(self):
        patch=self.chart_patch();out=io.StringIO()
        with contextlib.redirect_stdout(out):updates.main(['chart','--checkout',str(self.repo),'--accepted-sha',self.accepted,'--patch',str(patch)])
        self.assertEqual(out.getvalue().strip(),self.git('rev-parse','HEAD').strip())
        target,manifest=self.feed_inputs();out=io.StringIO()
        with contextlib.redirect_stdout(out):updates.main(['feed','--checkout',str(self.repo),'--target',str(target),'--manifest',str(manifest)])
        self.assertEqual(out.getvalue().strip(),self.git('rev-parse','HEAD').strip())
        self.assertEqual(self.git('remote'), '')


if __name__=='__main__':unittest.main()
