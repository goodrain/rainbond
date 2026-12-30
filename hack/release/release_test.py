"""Unit tests for hack/release/release.py (stdlib only, no network).

Run: python3 -m unittest discover -s hack/release -p '*_test.py'
"""

import copy
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error

import release

HERE = os.path.dirname(os.path.abspath(__file__))


def _entry(tag, date="2026-01-01"):
    return release.upgrade_entry(tag, date)


def _producer(tag="v6.13.0-release"):
    owners={name:{'kind':'git','repository':'https://github.com/goodrain/'+name,'commit':str(i)*40}
            for i,name in enumerate(('rainbond','rainbond-console','rainbond-ui','rainbond-operator','rainbond-chart'),1)}
    images={};refs=[]
    for role in ('rbd-api','rbd-chaos','rbd-worker','rbd-init-probe','rbd-mq','rainbond-operator','rainbond','rainbond-ui'):
        owner='rainbond-console'if role=='rainbond'else'rainbond-ui'if role=='rainbond-ui'else'rainbond-operator'if role=='rainbond-operator'else'rainbond'
        primary='docker.io/rainbond/'+role+':'+tag+'@sha256:'+hashlib.sha256(role.encode()).hexdigest()
        images[role]={'image':primary,'source_commit':owners[owner]['commit']}
        refs.append({'role':role,'reference':primary,'alias_of':None})
        if role!='rainbond-ui':
            refs.append({'role':role,'reference':release.ALLOWED_IMAGE_PREFIX+role+':'+tag+'@sha256:'+hashlib.sha256(('mirror-'+role).encode()).hexdigest(),
                         'alias_of':primary})
    return {'schema_version':2,'kind':'rainbond-normal-release-platform-producer','test_only':False,'tag':tag,
            'source_origins':owners,'images':images,'registry_refs':refs,
            'producer':{'repository':'goodrain/rainbond','run_id':500,'attempt':1,'source_sha':'a'*40,'workflow_path':'.github/workflows/release.yml'}}


class TagTest(unittest.TestCase):
    def test_parse_and_chart_version(self):
        self.assertEqual(release.parse_tag("v6.9.12-release"), (6, 9, 12))
        self.assertEqual(release.chart_version("v6.10.0-release"), "6.10.0")

    def test_rejects_non_release_tags(self):
        for tag in ["v6.9.12", "6.9.12-release", "v6.9-release", "v6.9.12-dev", "v6.9.12-release\n"]:
            with self.assertRaises(release.ReleaseError, msg=tag):
                release.parse_tag(tag)


class UpgradeVersionsTest(unittest.TestCase):
    # capability_id: rainbond.release.digest-pinned-upgrade-feed
    def test_formal_feed_uses_the_actual_aliyun_alias_digest_of_each_primary_producer(self):
        proof=_producer();entry=release.upgrade_entry(proof['tag'],'2026-12-09',proof)
        for name,role in release.UPGRADE_COMPONENTS.items():
            alias=next(row for row in proof['registry_refs']if row['role']==role and row['alias_of'])
            self.assertEqual(entry['images'][name],alias['reference'])
            self.assertIn('@sha256:',entry['images'][name])
            self.assertNotEqual(alias['reference'].rsplit('@',1)[1],alias['alias_of'].rsplit('@',1)[1])

    def test_upgrade_targets_preserve_original_mq_but_complete_install_inventory_keeps_new_mq(self):
        expected = {'rbd-api', 'rbd-app-ui', 'rbd-chaos', 'rbd-worker'}
        proof = _producer()
        for producer in (None, proof):
            entry = release.upgrade_entry(proof['tag'], '2026-12-10', producer)
            self.assertEqual(set(entry['images']), expected)
            self.assertNotIn('rbd-mq', entry['images'])
        self.assertIn('docker.io/rainbond/rbd-mq', release.RELEASE_IMAGES)
        self.assertIn(release.ALLOWED_IMAGE_PREFIX + 'rbd-mq', release.RELEASE_IMAGES)
        self.assertIn('rbd-mq', proof['images'])
        self.assertEqual(len(proof['registry_refs']), 15)

    def test_formal_feed_rejects_test_wrong_release_or_foreign_source_producers(self):
        for change in (lambda p:p.update(schema_version=1),lambda p:p.update(kind='fixture'),
                       lambda p:p.update(test_only=True),lambda p:p.pop('test_only'),lambda p:p.update(tag='v6.12.0-release'),
                       lambda p:p['source_origins']['rainbond'].update(repository='https://github.com/other/rainbond'),
                       lambda p:p['source_origins']['rainbond-console'].update(commit='not-a-sha'),
                       lambda p:p['source_origins']['rainbond-console'].update(commit=None),
                       lambda p:p['producer'].update(repository='other/rainbond'),
                       lambda p:p['producer'].update(source_sha=None),
                       lambda p:p['images']['rainbond'].update(source_commit='f'*40)):
            with self.subTest(change=change):
                proof=_producer();change(proof)
                with self.assertRaises(release.ReleaseError):release.upgrade_entry('v6.13.0-release','2026-12-09',proof)

    def test_formal_feed_rejects_missing_duplicate_or_unbound_primary_and_mirror_refs(self):
        changes=(lambda p:p['registry_refs'].pop(0),lambda p:p['registry_refs'].append(copy.deepcopy(p['registry_refs'][0])),
                 lambda p:p['registry_refs'].append(copy.deepcopy(p['registry_refs'][1])),
                 lambda p:p['registry_refs'][1].update(reference='registry.invalid/goodrain/rbd-api:v6.13.0-release@sha256:'+'a'*64),
                 lambda p:p['registry_refs'][1].update(reference=release.ALLOWED_IMAGE_PREFIX+'rbd-api:v6.12.0-release@sha256:'+'a'*64),
                 lambda p:p['registry_refs'][1].update(reference=release.ALLOWED_IMAGE_PREFIX+'rbd-api:v6.13.0-release@sha256:bad'),
                 lambda p:p['registry_refs'][1].update(alias_of='docker.io/rainbond/rbd-api:v6.13.0-release@sha256:'+'0'*64),
                 lambda p:p['registry_refs'][1].update(reference=None),
                 lambda p:p['registry_refs'][0].update(alias_of=p['registry_refs'][0]['reference']),
                 lambda p:p['images']['rbd-api'].update(image=None),
                 lambda p:p['images']['rbd-api'].update(image='docker.io/other/rbd-api:v6.13.0-release@sha256:'+'a'*64))
        for change in changes:
            with self.subTest(change=change):
                proof=_producer();change(proof)
                with self.assertRaises(release.ReleaseError):release.upgrade_entry(proof['tag'],'2026-12-09',proof)

    def test_pinned_feed_is_idempotent_and_refuses_changed_producer_or_legacy_content(self):
        proof=_producer();tag=proof['tag'];entry=release.upgrade_entry(tag,'2026-12-09',proof)
        self.assertEqual(release.add_upgrade_version([entry],tag,'2026-12-09',proof),([entry],False))
        changed=copy.deepcopy(proof)
        changed['registry_refs'][1]['reference']=changed['registry_refs'][1]['reference'].rsplit('@',1)[0]+'@sha256:'+'f'*64
        for entries,candidate in (([entry],changed),([_entry(tag,'2026-12-09')],proof)):
            with self.assertRaises(release.ReleaseError):release.add_upgrade_version(entries,tag,'2026-12-09',candidate)

    def test_upgrade_cli_reads_the_bounded_original_producer_and_writes_pinned_feed(self):
        proof=_producer()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);source=root/'producer.json';source.write_text(json.dumps(proof))
            feed=root/'feed.json';feed.write_text('[]\n');output=root/'out.json'
            args=['upgrade-versions',proof['tag'],'--file',str(feed),'--output',str(output),'--date','2026-12-09','--producer',str(source)]
            self.assertEqual(release.main(args),0)
            self.assertEqual(json.loads(output.read_bytes()),[release.upgrade_entry(proof['tag'],'2026-12-09',proof)])
            output.unlink();source.write_bytes(b'x'*(4*1024*1024+1))
            self.assertEqual(release.main(args),1)
            self.assertFalse(output.exists())

    def test_entry_matches_published_shape(self):
        e = _entry("v6.9.11-release", "2026-10-12")
        self.assertEqual(e["detail"]["body"], "")
        self.assertEqual(e["detail"]["html_url"],
                         "https://github.com/goodrain/rainbond/releases/tag/v6.9.11-release")
        self.assertEqual(list(e["images"]), ["rbd-api", "rbd-app-ui", "rbd-chaos", "rbd-worker"])
        self.assertEqual(e["images"]["rbd-app-ui"],
                         "registry.cn-hangzhou.aliyuncs.com/goodrain/rainbond:v6.9.11-release")

    # capability_id: rainbond.release.inline-upgrade-notes
    def test_upgrade_feed_embeds_notes_without_changing_image_selection(self):
        tag = "v6.13.1-release"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            feed = root / "feed.json"
            notes = root / "notes.md"
            feed.write_text("[]")
            notes.write_text("## 更新内容\n\n- 修复组件状态显示。\n- 支持断点续传。\n", encoding="utf-8")
            args = ["upgrade-versions", tag, "--file", str(feed), "--date", "2026-12-23",
                    "--notes-file", str(notes)]
            self.assertEqual(release.main(args), 0)
            saved = feed.read_bytes()
            entry, = json.loads(saved)
            self.assertEqual(entry["detail"]["body"], notes.read_text(encoding="utf-8").strip())
            self.assertEqual(entry["images"], _entry(tag, "2026-12-23")["images"])
            self.assertEqual(release.main(args), 0)
            self.assertEqual(saved, feed.read_bytes())

    def test_release_notes_do_not_replace_reviewed_text_or_loosen_release_guards(self):
        tag, date = "v6.13.0-release", "2026-12-10"
        old = _entry(tag, date)
        old["detail"]["body"] = "For update details, reference: " + old["detail"]["html_url"] + "."
        entries, changed = release.add_upgrade_version([old], tag, date, notes="更新说明")
        self.assertTrue(changed)
        self.assertEqual(entries[0]["detail"]["body"], "更新说明")
        self.assertTrue(old["detail"]["body"].startswith("For update details"))
        self.assertEqual(release.add_upgrade_version(entries, tag, date, notes="新文案"), (entries, False))
        entries[0]["images"]["rbd-api"] += "-other"
        with self.assertRaises(release.ReleaseError):
            release.add_upgrade_version(entries, tag, date, notes="新文案")

    def test_notes_remove_link_only_placeholders_and_generated_attribution(self):
        tag = "v6.13.1-release"
        url = "https://github.com/goodrain/rainbond/releases/tag/" + tag
        for placeholder in ("", "  ", url, "For update details, reference: " + url + ".",
                            "**Full Changelog**: https://github.com/goodrain/rainbond/compare/a...b"):
            self.assertEqual(release.upgrade_entry(tag, "2026-12-23", notes=placeholder)["detail"]["body"], "")
        generated = ("## What's Changed\n* Improve startup checks by @author in "
                     "https://github.com/goodrain/rainbond/pull/1\n\n## New Contributors\n* @author")
        self.assertEqual(release.upgrade_entry(tag, "2026-12-23", notes=generated)["detail"]["body"],
                         "* Improve startup checks")

    def test_normal_upgrade_feed_preserves_mq_while_full_install_inventory_keeps_it(self):
        entry = _entry("v6.13.0-release", "2026-12-10")
        self.assertEqual(set(entry["images"]),
                         {"rbd-api", "rbd-app-ui", "rbd-chaos", "rbd-worker"})
        self.assertNotIn("rbd-mq", entry["images"])
        self.assertEqual(release.UPGRADE_COMPONENTS,
                         {"rbd-api": "rbd-api", "rbd-app-ui": "rainbond",
                          "rbd-chaos": "rbd-chaos", "rbd-worker": "rbd-worker"})
        self.assertIn("docker.io/rainbond/rbd-mq", release.RELEASE_IMAGES)
        self.assertIn("registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-mq", release.RELEASE_IMAGES)

    def test_add_prepends_newest(self):
        entries = [_entry("v6.9.11-release"), _entry("v6.9.10-release")]
        out, changed = release.add_upgrade_version(entries, "v6.9.12-release", "2026-11-01")
        self.assertTrue(changed)
        self.assertEqual([e["version"] for e in out],
                         ["v6.9.12-release", "v6.9.11-release", "v6.9.10-release"])

    def test_sorts_by_semver_not_string(self):
        entries = [_entry("v6.9.11-release")]
        out, _ = release.add_upgrade_version(entries, "v6.10.0-release", "2026-11-01")
        self.assertEqual(out[0]["version"], "v6.10.0-release")

    def test_rerun_same_release_is_noop(self):
        entries = [_entry("v6.9.12-release", "2026-11-01"), _entry("v6.9.11-release")]
        out, changed = release.add_upgrade_version(entries, "v6.9.12-release", "2026-11-01")
        self.assertFalse(changed)
        self.assertEqual(out, entries)

    def test_conflicting_existing_entry_is_refused(self):
        entries = [_entry("v6.9.12-release", "2026-11-01")]
        with self.assertRaises(release.ReleaseError):
            release.add_upgrade_version(entries, "v6.9.12-release", "2026-11-02")

    def test_foreign_image_is_refused(self):
        bad = _entry("v6.9.12-release")
        bad["images"]["rbd-api"] = "docker.io/attacker/rbd-api:v6.9.12-release"
        with self.assertRaises(release.ReleaseError):
            release.validate_upgrade_versions([bad])

    def test_unsorted_feed_is_refused(self):
        with self.assertRaises(release.ReleaseError):
            release.validate_upgrade_versions([_entry("v6.9.10-release"), _entry("v6.9.11-release")])

    def test_china_date_from_utc_timestamp(self):
        # 2026-10-11 20:00 UTC is already 10-12 in Beijing.
        self.assertEqual(release.release_date_from_timestamp("2026-10-11T20:00:00Z"), "2026-10-12")

    def test_checked_in_feed_is_valid_and_round_trips(self):
        path = os.path.join(HERE, "upgrade-versions.json")
        with open(path, encoding="utf-8") as f:
            raw = f.read()
        entries = json.loads(raw)
        release.validate_upgrade_versions(entries)
        self.assertEqual(release.dump_upgrade_versions(entries), raw)


class StampTest(unittest.TestCase):
    SCRIPT = "#!/bin/bash\n\nRAINBOND_VERSION=${VERSION:-'v6.9.7-release'}\nOTHER=1\n"

    def test_install_script_only_changes_version_line(self):
        out = release.stamp_install_script(self.SCRIPT, "v6.9.12-release")
        self.assertEqual(out, self.SCRIPT.replace("v6.9.7-release", "v6.9.12-release"))

    def test_install_script_requires_exactly_one_line(self):
        with self.assertRaises(release.ReleaseError):
            release.stamp_install_script("#!/bin/bash\n", "v6.9.12-release")
        with self.assertRaises(release.ReleaseError):
            release.stamp_install_script(self.SCRIPT + self.SCRIPT, "v6.9.12-release")

    def test_chart_bump(self):
        chart = "apiVersion: v2\nname: rainbond\nversion: 6.9.10\nappVersion: v6\n"
        values = "Cluster:\n  enableHA: false\n  installVersion: v6.9.10-release\n"
        c, v = release.bump_chart(chart, values, "v6.9.11-release")
        self.assertIn("\nversion: 6.9.11\n", c)
        self.assertIn("appVersion: v6\n", c)
        self.assertEqual(v, "Cluster:\n  enableHA: false\n  installVersion: v6.9.11-release\n")

    def test_chart_never_moves_backwards(self):
        chart = "name: rainbond\nversion: 6.9.12\n"
        values = "  installVersion: v6.9.12-release\n"
        for tag in ["v6.9.12-release", "v6.9.11-release"]:
            self.assertEqual(release.bump_chart(chart, values, tag), (chart, values), tag)

    def test_chart_bump_ignores_nested_version_keys(self):
        chart = "name: rainbond\nversion: 6.9.10\ndependencies:\n  - name: x\n    version: 1.0.0\n"
        values = "  installVersion: v6.9.10-release\n"
        c, _ = release.bump_chart(chart, values, "v6.9.11-release")
        self.assertIn("    version: 1.0.0\n", c)


DOCS = """## 当前版本（稳定版）

| 版本号             | 文档链接 | 版本变更                               |
|-----------------| -------------------------------------- |------------------------------------|
| v6.9.x-release | [https://www.rainbond.com/docs](https://www.rainbond.com/docs) | [版本变更日志](https://github.com/goodrain/rainbond/releases) |

## 过往版本（不再维护）

在这里你可以找到过往版本的 Rainbond 文档。

| 版本号          | 文档链接                                                     | 版本变更                                                     |
| --------------- | ------------------------------------------------------------ | ------------------------------------------------------------ |
| v6.8.x-release | https://v6.8.rainbond.com/docs | [版本变更日志](https://github.com/goodrain/rainbond/releases/tag/v6.8.0-release) |
"""


class DocsVersionsTest(unittest.TestCase):
    def test_patch_release_does_not_touch_docs(self):
        text, changed = release.roll_docs_versions(DOCS, "v6.9.12-release")
        self.assertFalse(changed)
        self.assertEqual(text, DOCS)

    def test_new_minor_rolls_table(self):
        text, changed = release.roll_docs_versions(DOCS, "v6.10.0-release")
        self.assertTrue(changed)
        self.assertIn("| v6.10.x-release | [https://www.rainbond.com/docs]", text)
        self.assertNotIn("v6.9.x-release", text)
        # Past versions are not archived: only the current row changes.
        self.assertEqual(text, DOCS.replace("| v6.9.x-release |", "| v6.10.x-release |"))

    def test_older_release_leaves_docs_alone(self):
        text, changed = release.roll_docs_versions(DOCS, "v6.8.9-release")
        self.assertFalse(changed)
        self.assertEqual(text, DOCS)


class VerifyImagesTest(unittest.TestCase):
    @staticmethod
    def _index(*arches):
        return {"manifests": [{"platform": {"architecture": a, "os": "linux"}} for a in arches]
                + [{"platform": {"architecture": "unknown", "os": "unknown"}}]}

    def test_all_multi_arch(self):
        fetch = lambda image, tag: self._index("amd64", "arm64")
        self.assertEqual(release.verify_images("v6.9.11-release", fetch=fetch), [])

    def test_single_arch_and_missing_are_reported(self):
        def fetch(image, tag):
            if image.endswith("/rbd-api"):
                return {"mediaType": "application/vnd.docker.distribution.manifest.v2+json"}
            if image.endswith("/rbd-mq"):
                raise urllib.error.HTTPError(image, 404, "not found", {}, io.BytesIO())
            return self._index("amd64", "arm64")
        problems = release.verify_images("v6.9.11-release", fetch=fetch)
        self.assertTrue(any("rbd-api" in p and "amd64, arm64" in p for p in problems))
        self.assertTrue(any("rbd-mq" in p and "HTTP 404" in p for p in problems))

    def test_esgz_images_cover_everything_installed_except_the_ui(self):
        self.assertEqual(len(release.ESGZ_IMAGES), len(release.RELEASE_IMAGES) - 1)
        self.assertFalse(any(image.endswith("/rainbond-ui") for image in release.ESGZ_IMAGES))
        self.assertIn("registry.cn-hangzhou.aliyuncs.com/goodrain/rainbond", release.ESGZ_IMAGES)

    def test_bearer_challenge_is_followed(self):
        calls = []

        def get(url, headers=None):
            calls.append((url, dict(headers or {})))
            if url.startswith("https://auth.example/token"):
                return json.dumps({"token": "t0k"}).encode(), {}
            if "Authorization" not in (headers or {}):
                raise urllib.error.HTTPError(
                    url, 401, "unauthorized",
                    {"WWW-Authenticate": 'Bearer realm="https://auth.example/token",service="reg"'},
                    io.BytesIO())
            return json.dumps(self._index("amd64", "arm64")).encode(), {}

        m = release.fetch_manifest("docker.io/rainbond/rbd-api", "v1", get=get)
        self.assertEqual(release.manifest_arches(m), {"amd64", "arm64"})
        self.assertEqual(calls[0][0], "https://registry-1.docker.io/v2/rainbond/rbd-api/manifests/v1")
        self.assertIn("scope=repository:rainbond/rbd-api:pull", calls[1][0])
        self.assertEqual(calls[2][1]["Authorization"], "Bearer t0k")


class E2EGateTest(unittest.TestCase):
    SHAS = {"goodrain/rainbond": "a" * 40, "goodrain/rainbond-console": "b" * 40, "goodrain/rainbond-ui": "c" * 40}

    def prov(self, **kw):
        p = {"suite": "full", "result": "success", "run_id": 1, "sources": dict(self.SHAS)}
        p.update(kw)
        return p

    def test_green_full_run_of_same_commits_passes(self):
        self.assertEqual(release.check_e2e_provenance(self.prov(), self.SHAS), [])

    def test_failed_or_env_failure_blocks(self):
        for result in ["failure", "env_failure", None]:
            self.assertTrue(release.check_e2e_provenance(self.prov(result=result), self.SHAS), result)

    def test_fast_tier_does_not_count(self):
        self.assertTrue(release.check_e2e_provenance(self.prov(suite="fast"), self.SHAS))

    def test_main_moved_since_e2e_blocks(self):
        moved = dict(self.SHAS, **{"goodrain/rainbond-ui": "d" * 40})
        problems = release.check_e2e_provenance(self.prov(), moved)
        self.assertTrue(any("rainbond-ui" in p and "rerun E2E" in p for p in problems))

    def test_nightly_without_sources_blocks(self):
        self.assertTrue(release.check_e2e_provenance(self.prov(sources={}), self.SHAS))


class FeishuTest(unittest.TestCase):
    def test_signature_matches_feishu_algorithm(self):
        # HmacSHA256 keyed by "timestamp\nsecret" over an empty message, base64 encoded.
        import base64, hashlib, hmac
        expected = base64.b64encode(hmac.new(b"1599360473\ndemo", b"", hashlib.sha256).digest()).decode()
        self.assertEqual(release.feishu_sign("demo", 1599360473), expected)

    def test_payload_without_secret(self):
        p = release.feishu_payload("标题", ["第一行", "", "第二行"], "https://x/run/1")
        self.assertEqual(p["msg_type"], "post")
        body = p["content"]["post"]["zh_cn"]
        self.assertEqual(body["title"], "标题")
        self.assertEqual([c[0]["text"] for c in body["content"][:2]], ["第一行", "第二行"])
        self.assertEqual(body["content"][-1][0]["href"], "https://x/run/1")
        self.assertNotIn("sign", p)

    def test_payload_with_secret_is_signed(self):
        p = release.feishu_payload("t", ["x"], secret="demo", timestamp=1599360473)
        self.assertEqual(p["timestamp"], "1599360473")
        self.assertEqual(p["sign"], release.feishu_sign("demo", 1599360473))

    def test_notify_without_webhook_is_a_no_op(self):
        env = os.environ.pop("FEISHU_WEBHOOK", None)
        try:
            self.assertEqual(release.main(["notify", "--title", "t", "--line", "x"]), 0)
        finally:
            if env is not None:
                os.environ["FEISHU_WEBHOOK"] = env

    def test_notify_failure_does_not_fail(self):
        os.environ["FEISHU_WEBHOOK"] = "http://127.0.0.1:9/unreachable"
        try:
            self.assertEqual(release.main(["notify", "--title", "t", "--line", "x"]), 0)
        finally:
            del os.environ["FEISHU_WEBHOOK"]


if __name__ == "__main__":
    unittest.main()
