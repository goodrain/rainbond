// Minimal 6.12 -> 6.13 upgrade check: one source-built Node.js component runs on
// the official 6.12 baseline, survives the platform upgrade, and rebuilds on 6.13.
import { test, expect } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { ApiClient, ApiError } from './api/client.ts';
import { AppsApi } from './api/apps.api.ts';
import { ComponentsApi } from './api/components.api.ts';
import { SourceBuildApi } from './api/source-build.api.ts';
import { validateImages } from './policy.mjs';

const root = path.resolve(import.meta.dirname, '..');
const out = path.join(root, 'evidence');
const baseURL = 'http://127.0.0.1:7070';
function save(name, value) { fs.mkdirSync(out, { recursive: true }); fs.writeFileSync(path.join(out, name), JSON.stringify(value, null, 2) + '\n'); }
function shell(argv) { return execFileSync(argv[0], argv.slice(1), { encoding: 'utf8', timeout: 20 * 60 * 1000, stdio: ['ignore', 'pipe', 'pipe'] }).trim(); }
function kc(...args) { return shell(['docker', 'exec', process.env.UPGRADE_CONTAINER, '/bin/k3s', 'kubectl', ...args]); }
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

function gitFixture(name) {
  const work = path.join(root, 'sources', name + '-work'), bare = path.join(root, 'sources', name + '.git');
  fs.mkdirSync(work, { recursive: true });
  fs.writeFileSync(path.join(work, 'package.json'), JSON.stringify({ name: 'upgrade-smoke', version: '1.0.0', scripts: { start: 'node index.js' } }));
  fs.writeFileSync(path.join(work, 'index.js'), "require('http').createServer((q,r)=>r.end('cnb-upgrade-smoke '+process.version)).listen(process.env.PORT||8080,'0.0.0.0');\n");
  const env = { ...process.env, GIT_CONFIG_GLOBAL: '/dev/null', GIT_CONFIG_NOSYSTEM: '1', GIT_AUTHOR_NAME: 'upgrade-fixture', GIT_COMMITTER_NAME: 'upgrade-fixture', GIT_AUTHOR_EMAIL: 'fixture@example.invalid', GIT_COMMITTER_EMAIL: 'fixture@example.invalid' };
  const git = (...args) => execFileSync('git', args, { cwd: work, env, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim();
  git('init', '--initial-branch=main'); git('add', '.'); git('commit', '-m', 'test: upgrade smoke fixture');
  const commit = git('rev-parse', 'HEAD'), tag = 'upgrade-' + commit.slice(0, 16);
  git('tag', tag); git('clone', '--bare', work, bare);
  return { url: 'http://' + process.env.SOURCE_HOST + ':9080/' + name + '.git', ref: 'tag:' + tag, commit };
}

test.afterEach(async ({}, info) => { save('run-status.json', { suite: 'smoke', status: info.status, upgrade_request_acknowledged: fs.existsSync(path.join(out, 'upgrade-response.json')) }); });

test('a running 6.12 source component survives the 6.13 upgrade and rebuilds', async ({ request }) => {
  expect(process.env.RUNNER_ENVIRONMENT).toBe('github-hosted'); expect(process.env.GITHUB_REPOSITORY).toBe('goodrain/rainbond');
  const candidate = validateImages(JSON.parse(process.env.CANDIDATE_IMAGES));
  const install = JSON.parse(fs.readFileSync(path.join(out, 'baseline-install.json')));
  const architecture = install.architecture;
  const progress = phase => save('progress.json', { phase });

  progress('baseline-account');
  const username = 'upgrade-ci', secret = crypto.randomBytes(32).toString('base64url');
  const registration = await request.post(baseURL + '/console/users/register', { data: { user_name: username, email: 'upgrade@example.invalid', password: secret, password_repeat: secret, enter_name: 'upgrade-ci' } });
  expect(registration.ok(), 'fresh isolated registration must succeed').toBeTruthy();
  const api = new ApiClient(request, baseURL); await api.login(username, secret);
  const region = 'rainbond', added = await api.post('/console/teams/add-teams', { json: { team_alias: 'upgrade-ci', namespace: 'upgrade-ci', useable_regions: region, bind_existing_namespace: false } });
  const team = added.bean.tenant_name ?? added.bean.team_name; expect(team, 'created team').toBeTruthy();
  const apps = new AppsApi(api, team, region), components = new ComponentsApi(api, team, region), sources = new SourceBuildApi(api, team, region);
  const appName = 'upgrade-smoke'; await apps.createAppGroup(appName);
  const group = await apps.findAppGroupByName(appName); const groupId = group.group_id ?? group.app_id;

  async function versions(alias) {
    try { return await api.get(`/console/teams/${team}/apps/${alias}/version`, { params: { region_name: region, page_num: 1, page_size: 100 } }); }
    catch (error) { if (error instanceof ApiError && error.status === 404) return { list: [] }; throw error; }
  }
  async function buildAndRun(alias, name, phase) {
    progress(phase + '-build');
    const known = new Set(((await versions(alias)).list ?? []).map(row => row.event_id ?? row.build_version));
    await components.build(alias, { lowResources: false });
    const deadline = Date.now() + 25 * 60 * 1000; let row;
    while (Date.now() < deadline) {
      row = ((await versions(alias)).list ?? []).find(item => !known.has(item.event_id ?? item.build_version));
      if (row?.status === 'failure') throw Error(phase + ' build failed');
      if (row?.status === 'success') break;
      await sleep(5000);
    }
    expect(row?.status, phase + ' build result').toBe('success');
    progress(phase + '-run');
    await components.waitComponentStatus(groupId, name, ['running', '运行中'], 15 * 60 * 1000);
    save(name + '-' + phase + '.json', { build_version: row.build_version, event_id: row.event_id });
    return row;
  }

  progress('baseline-create');
  const name = 'node-smoke', git = gitFixture(name);
  const alias = await sources.createSourceComponent({ groupId, appName, componentName: name, gitUrl: git.url, codeVersion: git.ref, arch: architecture });
  await components.runCheck(alias, 10 * 60 * 1000);
  const before = await buildAndRun(alias, name, 'baseline');

  progress('upgrade');
  const upgrade = await api.post('/console/update', { json: candidate }); save('upgrade-response.json', upgrade);
  const deadline = Date.now() + 25 * 60 * 1000; let version = '';
  while (Date.now() < deadline) {
    try { version = (await (await request.get(baseURL + '/console/config/info')).json()).data.bean.version.value; if (version.startsWith('v6.13.0')) break; } catch {}
    await sleep(10000);
  }
  save('upgraded-version.json', { version });
  expect(version.startsWith('v6.13.0'), 'Console must serve 6.13 after the upgrade').toBeTruthy();
  await api.login(username, secret);
  shell(['python3', path.join(root, 'harness/runner.py'), 'verify-images']);
  expect(JSON.parse(kc('get', 'ns', 'rbd-system', '-o', 'json')).metadata.uid, 'same installation').toBe(install.rbd_system_uid);

  progress('after-migrations');
  const pending = kc('-n', 'rbd-system', 'exec', 'deploy/rbd-app-ui', '--', 'sh', '-c', 'cd /app/ui && python manage.py showmigrations 2>/dev/null | grep -c "\\[ \\]" || true');
  save('pending-migrations.json', { pending: Number(pending) });
  expect(Number(pending), 'unapplied Console migrations after the upgrade').toBe(0);

  progress('after-still-running');
  await components.waitComponentStatus(groupId, name, ['running', '运行中'], 10 * 60 * 1000);
  const after = await buildAndRun(alias, name, 'after');
  expect(after.build_version).not.toBe(before.build_version);
  save('result.json', { suite: 'smoke', architecture, upgraded_version: version, baseline_build: before.build_version, after_build: after.build_version, passed: true });
});
