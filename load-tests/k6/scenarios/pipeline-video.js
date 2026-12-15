// Single local executor. Reject a whole rate point on any dropped/missing iteration.
// https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/
// https://grafana.com/docs/k6/latest/javascript-api/k6-execution/
// https://grafana.com/docs/k6/latest/using-k6/metrics/create-custom-metrics/
// https://grafana.com/docs/k6/latest/using-k6/thresholds/
import exec from 'k6/execution';
import http from 'k6/http';
import { Counter, Rate, Trend } from 'k6/metrics';

const rate = Number(__ENV.PER_MINUTE);
const seconds = Number(__ENV.SECONDS_TOTAL);
const port = Number(__ENV.LOOPBACK_PORT);
const planned = rate * seconds / 60;
if (![rate, seconds, port].every(x => Number.isInteger(x) && x > 0)
    || port > 65535 || !Number.isInteger(planned) || !__ENV.LOCAL_JWT) {
  throw new Error('Expected a local port, test JWT and an integral request count');
}
const scheduled = new Trend('scheduled_http_ms', true);
const launchLag = new Trend('launch_lag_ms', true);
const refused = new Rate('rejected_503');
const sent = new Counter('submitted');
const boundary = new Counter('outside_input_window');
const input = JSON.stringify({
  title: 'scale-out', category: 'IT', input_type: 'EXTERNAL_URL', source_url: 'https://youtu.be/offline',
});

export const options = {
  scenarios: {
    videos: {
      executor: 'constant-arrival-rate', rate, timeUnit: '1m', duration: seconds + 's',
      preAllocatedVUs: 12, gracefulStop: '65s',
    },
  },
  thresholds: {
    dropped_iterations: ['count==0'],
    submitted: ['count==' + planned],
  },
  maxRedirects: 0,
};

export default function () {
  const index = exec.scenario.iterationInTest;
  // Keep [start, end) even if a final iteration starts at the exact end deadline.
  if (index >= planned) {
    boundary.add(1);
    return;
  }
  const due = exec.scenario.startTime + index * 60000 / rate;
  const trace = __ENV.TRACE_PREFIX + index.toString(16).padStart(12, '0');
  const start = Date.now();
  const response = http.post('http://127.0.0.1:' + port + '/api/v1/videos', input, {
    timeout: '60s',
    headers: { 'Content-Type': 'application/json', Authorization: __ENV.LOCAL_JWT, 'X-Trace-Id': trace },
  });
  const end = Date.now();
  const status = response.status;
  sent.add(1);
  launchLag.add(start - due);
  scheduled.add(end - due, { status: String(status) });
  refused.add(status === 503);
  const video = status === 202 ? response.json('video_id') : null;
  console.log(JSON.stringify({
    index, due: due / 1000, start: start / 1000, end: end / 1000,
    status, video, trace, echo: response.headers['X-Trace-Id'] === trace,
  }));
}
