"""What mocha, jest and vitest print for a failing test and for a run that never reached one,
recorded from mocha 12.0.3, jest 30.5.2 and vitest 5.1.2 on Node 24 over a small project, with
stack frames cut and the project path shown as /work. A key reads runner-reporter-case."""

import re

_MARK = re.compile(r"<U\+([0-9A-F]{4})>")

_TEXT = {
    "mocha-assert": r"""
  t
    1) total of nothing is zero
    2) adds
    <U+2714> ok


  1 passing (2ms)
  2 failing

  1) t
       total of nothing is zero:

      AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:

1 !== 0

      + expected - actual

      -1
      +0


  2) t
       adds:

      AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:

4 !== 3

      + expected - actual

      -4
      +3
""",
    "mocha-missing": r"""
  t
    1) shout
    <U+2714> ok


  1 passing (2ms)
  1 failing

  1) t
       shout:
     TypeError: lib.shout is not a function
""",
    "mocha-hook": r"""
  t
    1) "before each" hook for "x"


  0 passing (2ms)
  1 failing

  1) t
       "before each" hook for "x":
     Error: boom
""",
    "mocha-syntax": r"""
 Exception during run: /work/test/a.test.js:3
 function (
 ^^^^^^^^

SyntaxError: Function statements require a function name
""",
    "mocha-pkg": r"""
 Exception during run: Error: Cannot find module 'nope-pkg'
Require stack:
- /work/test/a.test.js
  code: 'MODULE_NOT_FOUND',
  requireStack: [
    '/work/test/a.test.js'
  ]
}
""",
    "mocha-nofiles": r"""
Error: No test files found: "test/none.js"
""",
    "mocha-unhandled": r"""
  t
    <U+2714> x
    <U+2714> y


  2 passing (1ms)

file:///work/node_modules/mocha/lib/runner.js:1110
    throw err;
    ^

Error: late

Node.js v24.22.3
""",
    "mocha-dot-assert": r"""
  !!.

  1 passing (3ms)
  2 failing

  1) t
       total of nothing is zero:

      AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:

1 !== 0

      + expected - actual

      -1
      +0


  2) t
       adds:

      AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:

4 !== 3

      + expected - actual

      -4
      +3
""",
    "mocha-dot-hook": r"""
  !

  0 passing (1ms)
  1 failing

  1) t
       "before each" hook for "x":
     Error: boom
""",
    "mocha-dot-syntax": r"""
 Exception during run: /work/test/a.test.js:3
 function (
 ^^^^^^^^

SyntaxError: Function statements require a function name
""",
    "mocha-dot-unhandled": r"""
  ..

  2 passing (2ms)

file:///work/node_modules/mocha/lib/runner.js:1110
    throw err;
    ^

Error: late

Node.js v24.22.3
""",
    "mocha-json-assert": r"""
{
  "stats": {
    "suites": 1,
    "tests": 3,
    "passes": 1,
    "pending": 0,
    "failures": 2,
    "start": "2026-12-16T22:15:20.547Z",
    "end": "2026-12-16T22:15:20.549Z"
  },
  "tests": [
    {
      "title": "total of nothing is zero",
      "err": {
        "message": "Expected values to be strictly equal:\n\n1 !== 0\n",
        "name": "AssertionError",
        "diff": "simple"
      }
    },
    {
      "title": "adds",
      "err": {
        "message": "Expected values to be strictly equal:\n\n4 !== 3\n",
        "name": "AssertionError",
        "diff": "simple"
      }
    },
    {
      "title": "ok",
      "err": {}
    }
  ],
  "pending": [],
  "failures": [
    {
      "title": "total of nothing is zero",
      "err": {
        "message": "Expected values to be strictly equal:\n\n1 !== 0\n",
        "name": "AssertionError",
        "diff": "simple"
      }
    },
    {
      "title": "adds",
      "err": {
        "message": "Expected values to be strictly equal:\n\n4 !== 3\n",
        "name": "AssertionError",
        "diff": "simple"
      }
    }
  ],
  "passes": [
    {
      "title": "ok",
      "err": {}
    }
  ]
}
""",
    "mocha-json-hook": r"""
{
  "stats": {
    "suites": 1,
    "tests": 0,
    "passes": 0,
    "pending": 0,
    "failures": 1,
    "start": "2026-12-16T22:15:23.023Z",
    "end": "2026-12-16T22:15:23.024Z"
  },
  "tests": [],
  "pending": [],
  "failures": [
    {
      "title": "\"before each\" hook for \"x\"",
      "err": {
        "message": "boom"
      }
    }
  ],
  "passes": []
}
""",
    "mocha-json-syntax": r"""
 Exception during run: /work/test/a.test.js:3
 function (
 ^^^^^^^^

SyntaxError: Function statements require a function name
""",
    "mocha-json-unhandled": r"""
{
  "stats": {
    "suites": 1,
    "tests": 2,
    "passes": 2,
    "pending": 0,
    "failures": 0,
    "start": "2026-12-16T22:15:24.234Z",
    "end": "2026-12-16T22:15:24.235Z",
    "duration": 1
  },
  "tests": [
    {
      "title": "x",
      "fullTitle": "t x",
      "file": "/work/test/a.test.js",
      "duration": 0,
      "currentRetry": 0,
      "speed": "fast",
      "err": {}
    },
    {
      "title": "y",
      "fullTitle": "t y",
      "file": "/work/test/a.test.js",
      "duration": 0,
      "currentRetry": 0,
      "speed": "fast",
      "err": {}
    }
  ],
  "pending": [],
  "failures": [],
  "passes": [
    {
      "title": "x",
      "fullTitle": "t x",
      "file": "/work/test/a.test.js",
      "duration": 0,
      "currentRetry": 0,
      "speed": "fast",
      "err": {}
    },
    {
      "title": "y",
      "fullTitle": "t y",
      "file": "/work/test/a.test.js",
      "duration": 0,
      "currentRetry": 0,
      "speed": "fast",
      "err": {}
    }
  ]
}file:///work/node_modules/mocha/lib/runner.js:1110
    throw err;
    ^

Error: late

Node.js v24.22.3
""",
    "jest-assert": r"""
FAIL test/a.test.js
  <U+25CF> t <U+203A> total of nothing is zero

    expect(received).toBe(expected) // Object.is equality

    Expected: 0
    Received: 1

    > 1 | const eq=(a,b)=>expect(a).toBe(b);
        |                           ^
      2 | const {total}=require('../src/lib.cjs');
      3 | describe('t',()=>{it('total of nothing is zero',()=>{eq(total([]),0)});it('adds',()=>{eq(total([1,2]),3)});it('ok',()=>{})});
      4 |


  <U+25CF> t <U+203A> adds

    expect(received).toBe(expected) // Object.is equality

    Expected: 3
    Received: 4

    > 1 | const eq=(a,b)=>expect(a).toBe(b);
        |                           ^
      2 | const {total}=require('../src/lib.cjs');
      3 | describe('t',()=>{it('total of nothing is zero',()=>{eq(total([]),0)});it('adds',()=>{eq(total([1,2]),3)});it('ok',()=>{})});
      4 |


Test Suites: 1 failed, 1 total
Tests:       2 failed, 1 passed, 3 total
Snapshots:   0 total
Time:        0.13 s, estimated 1 s
Ran all test suites matching test/a.test.js.
""",
    "jest-missing": r"""
FAIL test/a.test.js
  <U+25CF> t <U+203A> shout

    TypeError: lib.shout is not a function

      1 | const eq=(a,b)=>expect(a).toBe(b);
      2 | const lib=require('../src/lib.cjs');
    > 3 | describe('t',()=>{it('shout',()=>{eq(lib.shout(''),'!')});it('ok',()=>{})});
        |                                          ^
      4 |


Test Suites: 1 failed, 1 total
Tests:       1 failed, 1 passed, 2 total
Snapshots:   0 total
Time:        0.124 s, estimated 1 s
Ran all test suites matching test/a.test.js.
""",
    "jest-hook": r"""
FAIL test/a.test.js
  <U+25CF> t <U+203A> x

    boom

      1 | const eq=(a,b)=>expect(a).toBe(b);
    > 2 | describe('t',()=>{beforeEach(()=>{throw new Error('boom')});it('x',()=>{});it('y',()=>{})});
        |                                         ^
      3 |


  <U+25CF> t <U+203A> y

    boom

      1 | const eq=(a,b)=>expect(a).toBe(b);
    > 2 | describe('t',()=>{beforeEach(()=>{throw new Error('boom')});it('x',()=>{});it('y',()=>{})});
        |                                         ^
      3 |


Test Suites: 1 failed, 1 total
Tests:       2 failed, 2 total
Snapshots:   0 total
Time:        0.125 s
Ran all test suites matching test/a.test.js.
""",
    "jest-syntax": r"""
FAIL test/a.test.js
  <U+25CF> Test suite failed to run

    Jest encountered an unexpected token

    Jest failed to parse a file. This happens e.g. when your code or its dependencies use non-standard JavaScript syntax, or when Jest is not configured to support such syntax.

    Out of the box Jest supports Babel, which will be used to transform your files into valid JS based on your Babel configuration.

    By default "node_modules" folder is ignored by transformers.

    Here's what you can do:
     <U+2022> If you are trying to use TypeScript, see https://jestjs.io/docs/getting-started#using-typescript
     <U+2022> To have some of your "node_modules" files transformed, you can specify a custom "transformIgnorePatterns" in your config.
     <U+2022> If you need a custom transformation, specify a "transform" option in your config.
     <U+2022> If you simply want to mock your non-JS modules (e.g. binary assets) you can stub them out with the "moduleNameMapper" config option.

    You'll find more details and examples of these config options in the docs:
    https://jestjs.io/docs/configuration
    For information about custom transformations, see:
    https://jestjs.io/docs/code-transformation

    Details:

    SyntaxError: /work/test/a.test.js: Unexpected token (3:10)

      1 | const eq=(a,b)=>expect(a).toBe(b);
      2 | describe('t',()=>{it('x',()=>{ eq(1,1) });
    > 3 |  function (
        |           ^
      4 |


Test Suites: 1 failed, 1 total
Tests:       0 total
Snapshots:   0 total
Time:        0.206 s, estimated 1 s
Ran all test suites matching test/a.test.js.
""",
    "jest-pkg": r"""
FAIL test/a.test.js
  <U+25CF> Test suite failed to run

    Cannot find module 'nope-pkg' from 'test/a.test.js'

      1 | const eq=(a,b)=>expect(a).toBe(b);
    > 2 | const p=require('nope-pkg');
        |         ^
      3 | describe('t',()=>{it('x',()=>{})});
      4 |


Test Suites: 1 failed, 1 total
Tests:       0 total
Snapshots:   0 total
Time:        0.129 s
Ran all test suites matching test/a.test.js.
""",
    "jest-nofiles": r"""
No tests found, exiting with code 1
Run with `--passWithNoTests` to exit with code 0
In /work
  7 files checked.
  testMatch: **/__tests__/**/*.?([mc])[jt]s?(x), **/?(*.)+(spec|test).?([mc])[jt]s?(x) - 0 matches
  testPathIgnorePatterns: /node_modules/ - 7 matches
  testRegex:  - 0 matches
Pattern: test/none.js - 0 matches
""",
    "jest-unhandled": r"""
Test Suites: 1 passed, 1 total
Tests:       2 passed, 2 total
Snapshots:   0 total
Time:        0.109 s, estimated 1 s
Ran all test suites matching test/a.test.js.
/work/test/a.test.js:7
  throw new Error('late');
  ^

Error: late

Node.js v24.22.3
""",
    "jest-json-assert": r"""
{"numFailedTestSuites":1,"numFailedTests":2,"numPassedTestSuites":0,"numPassedTests":1,"numTotalTests":3,"success":false,"testResults":[{"assertionResults":[{"failing":false,"failureMessages":["Error: expect(received).toBe(expected) // Object.is equality\n\nExpected: 0\nReceived: 1\n    at toBe (/work/test/a.test.js:"],"invocations":1,"numPassingAsserts":0,"retryMessages":[],"retryReasons":[],"status":"failed","title":"total of nothing is zero","startAt":1797459321045},{"failing":false,"failureMessages":["Error: expect(received).toBe(expected) // Object.is equality\n\nExpected: 3\nReceived: 4\n    at toBe (/work/test/a.test.js:"],"invocations":1,"numPassingAsserts":0,"retryMessages":[],"retryReasons":[],"status":"failed","title":"adds","startAt":1797459321052},{"failing":false,"failureMessages":[],"invocations":1,"numPassingAsserts":0,"retryMessages":[],"retryReasons":[],"status":"passed","title":"ok","startAt":1797459321052}],"message":"  <U+25CF> t <U+203A> total of nothing is zero\n\n    expect(received).toBe(expected) // Object.is equality\n\n    Expected: 0\n    Receive","name":"/work/test/a.test.js","status":"failed","summary":""}]}
""",
    "jest-json-hook": r"""
{"numFailedTestSuites":1,"numFailedTests":2,"numPassedTestSuites":0,"numPassedTests":0,"numTotalTests":2,"success":false,"testResults":[{"assertionResults":[{"failing":false,"failureMessages":["Error: boom\n    at Object.<anonymous> (/work/test/a.test.js:2:41)\n    at Promise.finally.completed (/work/node_modules/j"],"invocations":1,"numPassingAsserts":0,"retryMessages":[],"retryReasons":[],"status":"failed","title":"x","startAt":1797459323509},{"failing":false,"failureMessages":["Error: boom\n    at Object.<anonymous> (/work/test/a.test.js:2:41)\n    at Promise.finally.completed (/work/node_modules/j"],"invocations":1,"numPassingAsserts":0,"retryMessages":[],"retryReasons":[],"status":"failed","title":"y","startAt":1797459323514}],"message":"  <U+25CF> t <U+203A> x\n\n    boom\n\n      1 | const eq=(a,b)=>expect(a).toBe(b);\n    > 2 | describe('t',()=>{beforeEach(()=>{throw new ","name":"/work/test/a.test.js","status":"failed","summary":""}]}
""",
    "jest-json-syntax": r"""
{"numFailedTestSuites":1,"numFailedTests":0,"numPassedTestSuites":0,"numPassedTests":0,"numTotalTests":0,"success":false,"testResults":[{"assertionResults":[],"coverage":{},"message":"  <U+25CF> Test suite failed to run\n\n    Jest encountered an unexpected token\n\n    Jest failed to parse a file. This happens e.","name":"/work/test/a.test.js","status":"failed","summary":""}]}
""",
    "jest-json-unhandled": r"""
{"numFailedTestSuites":0,"numFailedTests":0,"numPassedTestSuites":1,"numPassedTests":2,"numTotalTests":2,"success":true,"testResults":[{"assertionResults":[{"failing":false,"failureMessages":[],"invocations":1,"numPassingAsserts":0,"retryMessages":[],"retryReasons":[],"status":"passed","title":"x","startAt":1797459324726},{"failing":false,"failureMessages":[],"invocations":1,"numPassingAsserts":0,"retryMessages":[],"retryReasons":[],"status":"passed","title":"y","startAt":1797459324727}],"message":"","name":"/work/test/a.test.js","status":"passed","summary":""}]}
""",
    "vitest-default-hook": r"""
 RUN  v5.1.2 /work

 <U+276F> test/a.test.js (2 tests | 2 failed) 3ms
   <U+276F> t (2)
     <U+00D7> x 2ms
     <U+00D7> y 0ms

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Failed Tests 2 <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>

 FAIL  test/a.test.js > t > x
 FAIL  test/a.test.js > t > y
Error: boom
 <U+276F> test/a.test.js:2:41
      1| import {describe,it,expect,beforeEach} from 'vitest';
      2| describe('t',()=>{beforeEach(()=>{throw new Error('boom')});it('x',()=<U+2026>
       |                                         ^
      3|

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>[1/1]<U+23AF>


 Test Files  1 failed (1)
      Tests  2 failed (2)
   Start at  14:15:00
   Duration  97ms (import 43%, transform 21%, tests 21%, worker 15%, environment 1%)
""",
    "vitest-default-unhandled": r"""
 RUN  v5.1.2 /work

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Unhandled Errors <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>

Vitest caught 1 unhandled error during the test run.
This might cause false positive tests. Resolve unhandled errors to make sure your tests are not affected.

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Uncaught Exception <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>
Error: late
 <U+276F> Timeout._onTimeout test/a.test.js:3:23
      1| import {describe,it,expect,beforeEach} from 'vitest';
      2| describe('t',()=>{it('x',()=>{});it('y',()=>{})});
      3| setTimeout(()=>{throw new Error('late')},5);
       |                       ^
      4| it('slow',async()=>{await new Promise(r=>setTimeout(r,50))});
      5|
 <U+276F> listOnTimeout node:internal/timers:685:17
 <U+276F> process.processTimers node:internal/timers:618:7

This error originated in "test/a.test.js" test file. It doesn't mean the error was thrown inside the file itself, but while it was running.
The last test to run before this error was "slow". This means either:
- the error was thrown while Vitest was running this test, or
- the error was thrown after the test completed, and this was the most recent test at that point.
<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>


 Test Files  1 passed (1)
      Tests  3 passed (3)
     Errors  1 error
   Start at  14:15:02
   Duration  144ms (tests 82%, import 9%, transform 5%, worker 4%)
""",
    "vitest-dot-assert": r"""
 RUN  v5.1.2 /work

xx<U+00B7>

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Failed Tests 2 <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>

 FAIL  test/a.test.js > t > total of nothing is zero
AssertionError: expected 1 to be +0 // Object.is equality

- Expected
+ Received

- 0
+ 1

 <U+276F> test/a.test.js:3:72
      1| import {describe,it,expect,beforeEach} from 'vitest';
      2| import {total} from '../src/lib.mjs';
      3| describe('t',()=>{it('total of nothing is zero',()=>{expect(total([]))<U+2026>
       |                                                                        ^
      4|

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>[1/2]<U+23AF>

 FAIL  test/a.test.js > t > adds
AssertionError: expected 4 to be 3 // Object.is equality

- Expected
+ Received

- 3
+ 4

 <U+276F> test/a.test.js:3:118
      1| import {describe,it,expect,beforeEach} from 'vitest';
      2| import {total} from '../src/lib.mjs';
      3| describe('t',()=>{it('total of nothing is zero',()=>{expect(total([]))<U+2026>
       |                                                                                                                      ^
      4|

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>[2/2]<U+23AF>


 Test Files  1 failed (1)
      Tests  2 failed | 1 passed (3)
   Start at  14:14:55
   Duration  100ms (import 37%, tests 29%, transform 21%, worker 13%)
""",
    "vitest-dot-missing": r"""
 RUN  v5.1.2 /work

x<U+00B7>

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Failed Tests 1 <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>

 FAIL  test/a.test.js > t > shout
TypeError: shout is not a function
 <U+276F> test/a.test.js:3:46
      1| import {describe,it,expect,beforeEach} from 'vitest';
      2| import * as lib from '../src/lib.mjs';
      3| describe('t',()=>{it('shout',()=>{expect(lib.shout('')).toBe('!')});it<U+2026>
       |                                              ^
      4|

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>[1/1]<U+23AF>


 Test Files  1 failed (1)
      Tests  1 failed | 1 passed (2)
   Start at  14:14:57
   Duration  97ms (import 42%, transform 25%, tests 18%, worker 14%)
""",
    "vitest-dot-hook": r"""
 RUN  v5.1.2 /work

xx

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Failed Tests 2 <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>

 FAIL  test/a.test.js > t > x
 FAIL  test/a.test.js > t > y
Error: boom
 <U+276F> test/a.test.js:2:41
      1| import {describe,it,expect,beforeEach} from 'vitest';
      2| describe('t',()=>{beforeEach(()=>{throw new Error('boom')});it('x',()=<U+2026>
       |                                         ^
      3|

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>[1/1]<U+23AF>


 Test Files  1 failed (1)
      Tests  2 failed (2)
   Start at  14:15:01
   Duration  96ms (import 43%, transform 20%, tests 20%, worker 16%, environment 1%)
""",
    "vitest-dot-syntax": r"""
 RUN  v5.1.2 /work



<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Failed Suites 1 <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>

 FAIL  test/a.test.js [ test/a.test.js ]
Error: Failed to parse source for import analysis because the content contains invalid JS syntax. If you are using JSX, make sure to name the file with the .jsx or .tsx extension.
  Plugin: vite:import-analysis
  File: /work/test/a.test.js:1:0
  1  |  import {describe,it,expect,beforeEach} from 'vitest';
     |  ^
  2  |  describe('t',()=>{it('x',()=>{});
  3  |   function (

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>[1/1]<U+23AF>


 Test Files  1 failed (1)
      Tests  no tests
   Start at  14:14:58
   Duration  100ms (worker 96%, environment 4%)
""",
    "vitest-dot-pkg": r"""
 RUN  v5.1.2 /work



<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Failed Suites 1 <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>

 FAIL  test/a.test.js [ test/a.test.js ]
Error: Cannot find package 'nope-pkg' imported from /work/test/a.test.js
 <U+276F> test/a.test.js:2:1
      1| import {describe,it,expect,beforeEach} from 'vitest';
      2| import p from 'nope-pkg';
       | ^
      3| describe('t',()=>{it('x',()=>{})});
      4|

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>[1/1]<U+23AF>


 Test Files  1 failed (1)
      Tests  no tests
   Start at  14:15:00
   Duration  103ms (worker 97%, environment 3%)
""",
    "vitest-dot-nofiles": r"""
 RUN  v5.1.2 /work


No test files found, exiting with code 1

filter: test/
include: **/*.{test,spec}.?(c|m)[jt]s?(x)
exclude:  **/node_modules/**, **/.git/**
""",
    "vitest-dot-unhandled": r"""
 RUN  v5.1.2 /work

<U+00B7><U+00B7><U+00B7>
<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Unhandled Errors <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>

Vitest caught 1 unhandled error during the test run.
This might cause false positive tests. Resolve unhandled errors to make sure your tests are not affected.

<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF> Uncaught Exception <U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>
Error: late
 <U+276F> Timeout._onTimeout test/a.test.js:3:23
      1| import {describe,it,expect,beforeEach} from 'vitest';
      2| describe('t',()=>{it('x',()=>{});it('y',()=>{})});
      3| setTimeout(()=>{throw new Error('late')},5);
       |                       ^
      4| it('slow',async()=>{await new Promise(r=>setTimeout(r,50))});
      5|
 <U+276F> listOnTimeout node:internal/timers:685:17
 <U+276F> process.processTimers node:internal/timers:618:7

This error originated in "test/a.test.js" test file. It doesn't mean the error was thrown inside the file itself, but while it was running.
The last test to run before this error was "slow". This means either:
- the error was thrown while Vitest was running this test, or
- the error was thrown after the test completed, and this was the most recent test at that point.
<U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF><U+23AF>


 Test Files  1 passed (1)
      Tests  3 passed (3)
     Errors  1 error
   Start at  14:15:03
   Duration  149ms (tests 81%, import 10%, transform 5%, worker 4%)
""",
    "vitest-json-assert": r"""
{"numTotalTestSuites":2,"numPassedTestSuites":0,"numFailedTestSuites":2,"numPendingTestSuites":0,"numTotalTests":3,"numPassedTests":1,"numFailedTests":2,"numPendingTests":0,"numTodoTests":0,"success":
JSON report written to /dev/stdout
""",
    "vitest-json-missing": r"""
{"numTotalTestSuites":2,"numPassedTestSuites":0,"numFailedTestSuites":2,"numPendingTestSuites":0,"numTotalTests":2,"numPassedTests":1,"numFailedTests":1,"numPendingTests":0,"numTodoTests":0,"success":
JSON report written to /dev/stdout
""",
    "vitest-json-hook": r"""
{"numTotalTestSuites":2,"numPassedTestSuites":0,"numFailedTestSuites":2,"numPendingTestSuites":0,"numTotalTests":2,"numPassedTests":0,"numFailedTests":2,"numPendingTests":0,"numTodoTests":0,"success":
JSON report written to /dev/stdout
""",
    "vitest-json-syntax": r"""
{"numTotalTestSuites":1,"numPassedTestSuites":0,"numFailedTestSuites":1,"numPendingTestSuites":0,"numTotalTests":0,"numPassedTests":0,"numFailedTests":0,"numPendingTests":0,"numTodoTests":0,"success":
JSON report written to /dev/stdout
""",
    "vitest-json-pkg": r"""
{"numTotalTestSuites":1,"numPassedTestSuites":0,"numFailedTestSuites":1,"numPendingTestSuites":0,"numTotalTests":0,"numPassedTests":0,"numFailedTests":0,"numPendingTests":0,"numTodoTests":0,"success":
JSON report written to /dev/stdout
""",
    "vitest-json-nofiles": r"""
{"numTotalTestSuites":0,"numPassedTestSuites":0,"numFailedTestSuites":0,"numPendingTestSuites":0,"numTotalTests":0,"numPassedTests":0,"numFailedTests":0,"numPendingTests":0,"numTodoTests":0,"success":
JSON report written to /dev/stdout
""",
    "vitest-json-unhandled": r"""
{"numTotalTestSuites":2,"numPassedTestSuites":2,"numFailedTestSuites":0,"numPendingTestSuites":0,"numTotalTests":3,"numPassedTests":3,"numFailedTests":0,"numPendingTests":0,"numTodoTests":0,"success":
JSON report written to /dev/stdout
""",
}
SAMPLES = {
    name: _MARK.sub(lambda m: chr(int(m[1], 16)), text).encode() for name, text in _TEXT.items()
}
