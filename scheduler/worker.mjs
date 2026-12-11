const WORKFLOW = 'https://api.github.com/repos/qiwiqiki/midway-stats-collector/actions/workflows/collect-steam-winrates.yml';
const CLOUD_RUN_TITLE = 'Steam winrates (Cloudflare)';
const MIN_RUN_INTERVAL_MS = 30 * 60 * 1000;

export async function scheduleCollection(token, scheduledTime, request = fetch) {
  if (!token) throw new Error('Missing GitHub dispatch secret.');
  const headers = {
    Authorization: `Bearer ${token}`,
    Accept: 'application/vnd.github+json',
    'X-GitHub-Api-Version': '2022-11-28',
    'User-Agent': 'MidwayWiki scheduled collection',
  };
  const history = await request(`${WORKFLOW}/runs?branch=main&per_page=20`, { headers });
  if (!history.ok) throw new Error(`GitHub run history request failed with HTTP ${history.status}.`);
  const { workflow_runs: runs } = await history.json();
  if (runs.some((run) => run.status !== 'completed')) {
    return 'Skipped while a collection is active.';
  }
  if (runs.some((run) => scheduledTime - Date.parse(run.created_at) < MIN_RUN_INTERVAL_MS)) {
    return 'Skipped because a collection started within 30 minutes.';
  }
  const hasPublishedCloudRun = runs.some(
    (run) => run.display_title === CLOUD_RUN_TITLE && run.conclusion === 'success',
  );
  const dispatch = await request(`${WORKFLOW}/dispatches`, {
    method: 'POST',
    headers: { ...headers, 'Content-Type': 'application/json' },
    body: JSON.stringify({
      ref: 'main',
      inputs: { mode: 'slice', source: 'cloudflare', publish_now: !hasPublishedCloudRun },
    }),
  });
  if (!dispatch.ok) throw new Error(`GitHub dispatch failed with HTTP ${dispatch.status}.`);
  return 'Dispatched Steam collection.';
}

export default {
  async scheduled(controller, env) {
    console.log(await scheduleCollection(env.GITHUB_DISPATCH_TOKEN, controller.scheduledTime));
  },
};
