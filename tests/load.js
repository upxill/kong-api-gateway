// Load test for the gateway. Run with:  k6 run tests/load.js
//
//   PROFILE  smoke (default), load, stress or soak    k6 run -e PROFILE=load tests/load.js
//   TARGET   /demo (default) or /health
//
// Only these two targets are allowed. /httpbin and /cached go to a public server that belongs to
// someone else, so never send load there.
import http from 'k6/http';
import { check } from 'k6';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'https://localhost:9443';
const TARGET = __ENV.TARGET || '/demo';
const PROFILE = __ENV.PROFILE || 'smoke';

// target is requests per second
const PROFILES = {
  smoke: [{ target: 5, duration: '5s' }, { target: 5, duration: '15s' }],
  load: [{ target: 50, duration: '30s' }, { target: 50, duration: '2m' }, { target: 0, duration: '10s' }],
  stress: [
    { target: 100, duration: '30s' }, { target: 200, duration: '30s' },
    { target: 400, duration: '30s' }, { target: 800, duration: '30s' },
  ],
  soak: [{ target: 20, duration: '30s' }, { target: 20, duration: '15m' }],
};

if (!['/demo', '/health'].includes(TARGET)) {
  throw new Error(`TARGET must be /demo or /health, not ${TARGET}`);
}
if (!PROFILES[PROFILE]) {
  throw new Error(`PROFILE must be one of: ${Object.keys(PROFILES).join(', ')}`);
}

// Stress is meant to find the limit, so it stops when the gateway starts to struggle
const stop = PROFILE === 'stress';

export const options = {
  insecureSkipTLSVerify: true, // self-signed certificate
  scenarios: {
    main: {
      executor: 'ramping-arrival-rate',
      startRate: 1,
      timeUnit: '1s',
      preAllocatedVUs: 20,
      maxVUs: stop ? 400 : 100,
      stages: PROFILES[PROFILE],
    },
  },
  thresholds: {
    http_req_failed: [{ threshold: 'rate<0.01', abortOnFail: stop, delayAbortEval: '10s' }],
    http_req_duration: [{ threshold: 'p(95)<500', abortOnFail: stop, delayAbortEval: '10s' }],
    checks: ['rate>0.99'],
    dropped_iterations: ['count<10'], // requests k6 could not start on time
  },
  summaryTrendStats: ['avg', 'med', 'p(95)', 'p(99)', 'max'],
};

const answered = {
  east: new Counter('answered_by_east'),
  west: new Counter('answered_by_west'),
};

export default function () {
  const response = http.get(BASE + TARGET, { timeout: '10s' });
  check(response, { 'status is 200': (r) => r.status === 200 });
  const region = response.headers['X-Region'];
  if (answered[region]) answered[region].add(1);
}

export function setup() {
  const response = http.get(BASE + TARGET);
  if (response.status !== 200) {
    exec.test.abort(`${BASE}${TARGET} answered ${response.status}. Fix that before testing load.`);
  }
}
