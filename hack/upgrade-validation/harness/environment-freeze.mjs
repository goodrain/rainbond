// Actual accepted requests cross a live snapshot switch. No MQ task is injected.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {
  createSession, createComponent, submitBuild, waitBuild, waitBuildPod,
  makeFixtureSource, makeAlias, verifyBuildObservation, ensure
} from './disconnected-business.mjs';

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const publicBuild = ({pod, ...value}) => value;

function write(file, value) {
  fs.writeFileSync(file + '.new', JSON.stringify(value), {mode:0o600});
  fs.renameSync(file + '.new', file);
}

export function publicIdentity(value) {
  ensure(value && ['event_id','build_version','service_id'].every(key=>typeof value[key]==='string'&&value[key]),
    'accepted original build identity required');
  return Object.fromEntries(['event_id','build_version','service_id'].map(key=>[key,value[key]]));
}

export function publicCase(value, identity) {
  const expected = publicIdentity(identity);
  ensure(['event_id','build_version','service_id'].every(key=>value?.[key]===expected[key]
    &&value?.request_identity?.[key]===expected[key]), 'a different successful request cannot replace the accepted build');
  const build=value?.build_pod, mount=value?.observed_dependency_mount;
  const parsed=mount?.mount_path?.match(/^\/grdata\/cnb\/releases\/([a-f0-9]{64})\/(amd64|arm64)$/);
  const mirror=parsed?'file://../../../../grdata/cnb/releases/'+parsed[1]+'/'+parsed[2]:null;
  const keys=['mount_path','host_path','read_only','architecture'];
  ensure(parsed&&mount.read_only===true&&mount.architecture===parsed[2]
    &&mount.host_path==='/opt/rainbond/grdata/cnb/releases/'+parsed[1]+'/'+parsed[2]
    &&value.snapshot_id===parsed[1]&&value.observed_snapshot_id===parsed[1]&&value.requested_snapshot_id===parsed[1]
    &&value.observed_dependency_mirror===mirror&&build?.observed_snapshot_id===parsed[1]
    &&build.observed_dependency_mirror===mirror&&keys.every(key=>build.observed_dependency_mount?.[key]===mount[key])
    &&build.dependency_mounts?.length===1&&build.dependency_mounts[0].read_only===true&&!build.dependency_mounts[0].sub_path
    &&['mount_path','host_path'].every(key=>build.dependency_mounts[0][key]===mount[key])
    &&build.pod_name===expected.service_id+'-'+expected.build_version
    &&build.observed_build_version===expected.build_version&&build.observed_service_id===expected.service_id,
    'actual build Pod SDK namespace, readonly mount and mirror must prove the selected snapshot');
  ensure(value?.actual_build_status === 'success' && value?.builder_run_verified === true
    && value?.runtime_version_verified === true && value?.new_pod_pull_verified === true
    && typeof value?.event_id === 'string' && typeof value?.snapshot_id === 'string',
  'message fields alone cannot prove actual frozen execution');
  return publicBuild(value);
}

if (process.env.BUSINESS_RUN_MODE === 'freeze') {
  const {test} = await import('@playwright/test');
  test('queued, source-fetch and in-flight accepted requests retain A after switching B', async ({request}) => {
    const context = JSON.parse(fs.readFileSync(process.env.BUSINESS_CONTEXT));
    const {freeze} = context, control = freeze.control;
    ensure(Number.isInteger(freeze.count) && freeze.count >= 2 && freeze.count <= 16, 'bounded actual concurrency required');
    const session = await createSession(request, context);
    const tickets = [], holders = [], cases = {};
    const prefix = 'freeze-' + crypto.randomBytes(4).toString('hex');
    let posts = 0;
    const notify = (phase, value={}) => write(path.join(control, 'phase.json'), {phase, ...value, observed_at_ms:Date.now()});
    const command = async wanted => {
      const deadline = Date.now() + 30 * 60 * 1000;
      while (Date.now() < deadline) {
        try {
          const value = JSON.parse(fs.readFileSync(path.join(control, 'command.json')));
          if (value.op === wanted) return;
        } catch (error) { if (error.code !== 'ENOENT' && !(error instanceof SyntaxError)) throw error; }
        await delay(100);
      }
      throw Error('controlled freeze operation did not arrive within its bound');
    };
    const stop = async c => {
      await session.lifecycle.stop([c.service_id]);
      await session.components.waitComponentStatus(session.groupId, c.name, ['closed','stopped','已关闭','已停止'], 180000);
    };
    try {
      context.runtime_snapshot = freeze.snapshots.a;
      const base = makeFixtureSource(context, freeze.fixture, prefix + '-base', {version:freeze.probes.a.expected});
      for (let index=0; index<freeze.count; index++) {
        const name = prefix + '-old-' + index;
        const source = makeAlias(context, base, name);
        holders.push(await createComponent(session, freeze.fixture, context,
          {name, source, probeExpected:freeze.probes.a.expected}));
      }
      const queuedSource = makeAlias(context, base, prefix + '-queued');
      const queued = await createComponent(session, freeze.fixture, context,
        {name:prefix + '-queued', source:queuedSource, probeExpected:freeze.probes.a.expected});
      notify('components-ready', {sources:holders.map(c=>({repository_name:c.source.repository_name})),
        queued_service_id:queued.service_id});

      await command('submit-inflight');
      const first = await submitBuild(session, holders[0], context); tickets.push(first); posts++;
      const pod = await waitBuildPod(session, holders[0], first, context);
      const actual = verifyBuildObservation([pod], holders[0], freeze.snapshots.a, first.started, first.identity);
      notify('inflight-running', {service_id:holders[0].service_id, build_pod_uid:pod.uid,
        build_image:actual.image, build_imageID:actual.imageID, actual_builder_run_verified:true});

      await command('submit-rest');
      for (const c of holders.slice(1)) {tickets.push(await submitBuild(session, c, context));posts++;}
      const queuedTicket = await submitBuild(session, queued, context); tickets.push(queuedTicket);posts++;
      notify('requests-submitted', {accepted_request_count:posts, service_ids:[...holders,queued].map(c=>c.service_id),
        request_identities:{in_flight:publicIdentity(first.identity),source_fetch:tickets.slice(1,freeze.count).map(ticket=>publicIdentity(ticket.identity)),
          queued:publicIdentity(queuedTicket.identity)}});

      await command('drain-inflight');
      cases.in_flight = publicCase(await waitBuild(session, holders[0], first, context, {expectedSnapshot:freeze.snapshots.a}), first.identity);
      await stop(holders[0]);
      notify('inflight-complete');
      cases.source_fetch = [];
      for (let index=1; index<holders.length; index++) {
        await command('drain-source-' + index);
        cases.source_fetch.push(publicCase(await waitBuild(session, holders[index], tickets[index], context,
          {expectedSnapshot:freeze.snapshots.a}), tickets[index].identity));
        await stop(holders[index]);
        notify('source-complete-' + index);
      }
      await command('drain-queued');
      cases.queued = publicCase(await waitBuild(session, queued, queuedTicket, context, {expectedSnapshot:freeze.snapshots.a}), queuedTicket.identity);
      await stop(queued);
      notify('queued-complete');

      await command('new-request');
      context.runtime_snapshot = freeze.snapshots.b;
      const fresh = await createComponent(session, freeze.fixture, context,
        {name:prefix + '-new', probeExpected:freeze.probes.b.expected});
      const newTicket = await submitBuild(session, fresh, context); tickets.push(newTicket);posts++;
      notify('new-request-submitted', {request_identity:publicIdentity(newTicket.identity)});
      await command('finish-new-request');
      cases.new_request = publicCase(await waitBuild(session, fresh, newTicket, context, {expectedSnapshot:freeze.snapshots.b}), newTicket.identity);
      await stop(fresh);
      const result = {schema_version:1,kind:'rainbond-frozen-build-execution',complete:true,test_only:false,
        architecture:context.architecture, cases, new_build_post_count:posts,
        retry_kind:'accepted-request-maintenance-requeue', failed_build_retry_supported:false,
        user_build_again_semantics:'new-request-uses-current-environment'};
      write(path.join(context.output,'freeze-builds.json'), result);
      notify('complete');
    } finally {
      for (const ticket of tickets) ticket?.observer?.stop();
    }
  });
}
