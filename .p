diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml
index 7a5959ef..3e53f751 100644
--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ -23,6 +23,7 @@ concurrency:
 jobs:
   changes:
     runs-on: ubuntu-latest
+    timeout-minutes: 10
     outputs:
       python: ${{ steps.paths.outputs.python }}
       dashboard: ${{ steps.paths.outputs.dashboard }}
@@ -61,6 +62,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.python == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 10
     steps:
       - uses: actions/checkout@v7
       - uses: astral-sh/setup-uv@v7
@@ -103,6 +105,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.pages == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 10
     steps:
       - uses: actions/checkout@v7
       - uses: astral-sh/setup-uv@v7
@@ -117,6 +120,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.heavy == 'true' || needs.changes.outputs.dashboard == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 45
     strategy:
       fail-fast: false
       matrix:
@@ -289,6 +293,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.heavy == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 10
     steps:
       - uses: actions/checkout@v7
       - uses: astral-sh/setup-uv@v7
@@ -301,6 +306,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.infra == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 35
     strategy:
       matrix:
         dir: [infra/bootstrap, infra/relay, infra/platform, infra/examples/existing-stack]
@@ -339,6 +345,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.infra == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 10
     strategy:
       matrix:
         dir: [infra/bootstrap, infra/relay, infra/platform, infra/examples/existing-stack]
@@ -391,6 +398,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.heavy == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 10
     env:
       RELAY_DYNAMODB_ENDPOINT: http://localhost:8000
       RELAY_REQUIRE_DYNAMODB: "1"
@@ -409,6 +417,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.heavy == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 45
     env:
       RELAY_DYNAMODB_ENDPOINT: http://localhost:8000
       RELAY_REQUIRE_DYNAMODB: "1"
@@ -437,6 +446,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.heavy == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 25
     strategy:
       fail-fast: false
       matrix:
@@ -490,6 +500,7 @@ jobs:
     needs: changes
     if: needs.changes.outputs.heavy == 'true' || needs.changes.outputs.dashboard == 'true'
     runs-on: ubuntu-latest
+    timeout-minutes: 25
     env:
       RELAY_DYNAMODB_ENDPOINT: http://localhost:8000
       RELAY_S3_ENDPOINT: http://127.0.0.1:9000
diff --git a/.github/workflows/pages.yml b/.github/workflows/pages.yml
index 63805e6f..520557a5 100644
--- a/.github/workflows/pages.yml
+++ b/.github/workflows/pages.yml
@@ -16,6 +16,7 @@ jobs:
   publish:
     if: github.ref == 'refs/heads/main'
     runs-on: ubuntu-latest
+    timeout-minutes: 10
     permissions:
       contents: read
       pages: write
diff --git a/.github/workflows/pr-title.yml b/.github/workflows/pr-title.yml
index 394d2d6b..cc5a8ad1 100644
--- a/.github/workflows/pr-title.yml
+++ b/.github/workflows/pr-title.yml
@@ -7,6 +7,7 @@ on:
 jobs:
   conventional:
     runs-on: ubuntu-latest
+    timeout-minutes: 10
     steps:
       - name: require conventional commit title
         env:
diff --git a/.github/workflows/release-please.yml b/.github/workflows/release-please.yml
index 4497b166..61a07c36 100644
--- a/.github/workflows/release-please.yml
+++ b/.github/workflows/release-please.yml
@@ -11,6 +11,7 @@ permissions:
 jobs:
   release-please:
     runs-on: ubuntu-latest
+    timeout-minutes: 10
     steps:
       - uses: googleapis/release-please-action@v5
         with:
