#!/usr/bin/env bats
# ─────────────────────────────────────────────────────────────────────────────
# BATS tests for .github/scripts/dependency-scan.sh — the whole driver
# ─────────────────────────────────────────────────────────────────────────────
# test_dependency_scan.bats covers the library the driver is built from. This
# suite runs the driver itself, end to end, against a faked upstream world
# (see dependency_scan_fakes.sh): every registry and AWS API it consults is a
# fake on PATH answering from a catalog of the pins in the tree the scan is
# pointed at, so a run is "everything current", "everything one release
# newer", "no credentials", "network down", or "nothing to parse" on request.
# The trees are a small hand-built checkout whose pins all agree (the only way
# to reach the all-clear exit deterministically), the real repository (the
# shapes the scan meets in production), and an empty directory (every
# missing-file branch at once).
#
# Run:  bats tests/BATS/test_dependency_scan_driver.bats
# ─────────────────────────────────────────────────────────────────────────────

load 'helpers.sh'

SCRIPT="$REPO_ROOT/.github/scripts/dependency-scan.sh"
LIB="$REPO_ROOT/.github/scripts/lib_dependency_scan.sh"
FAKE_LIB="$REPO_ROOT/tests/BATS/dependency_scan_fakes.sh"

# A 64-hex digest that is obviously fabricated.
DIGEST_A="1111111111111111111111111111111111111111111111111111111111111111"
DIGEST_B="2222222222222222222222222222222222222222222222222222222222222222"

setup() {
    # shellcheck source=.github/scripts/lib_dependency_scan.sh
    source "$LIB"
    FAKE_BIN="$BATS_TEST_TMPDIR/bin"
    export FAKE_CATALOG="$BATS_TEST_TMPDIR/catalog"
    export FAKE_LIB
    export CALLS="$BATS_TEST_TMPDIR/calls"
    : > "$CALLS"
    REAL_PYTHON3="$(command -v python3)"
    REAL_SHA256SUM="$(command -v sha256sum || true)"
    export REAL_PYTHON3 REAL_SHA256SUM
    # The library's constants helpers try `from gco.stacks.constants import`
    # before falling back to reading the source file. A host interpreter that
    # has the project installed (an editable install from another checkout,
    # say) would answer that import for an empty or fixture tree and hide the
    # fallback. Shadowing the package on PYTHONPATH leaves the tree under scan
    # as the only place it can come from: for `python3 -c` the working
    # directory precedes PYTHONPATH on sys.path, so a real checkout still wins.
    export FAKE_PYSHADOW="$BATS_TEST_TMPDIR/pyshadow"
    mkdir -p "$FAKE_PYSHADOW/gco"
    printf 'raise ImportError("gco is importable only from the tree under scan")\n' \
        > "$FAKE_PYSHADOW/gco/__init__.py"
    make_fakes
}

# ── The faked upstream world ─────────────────────────────────────────────────

make_fakes() {
    # curl: routes on the URL and answers from the catalog. Understands the
    # three call shapes the scan uses (body on stdout; `-o FILE -w %{http_code}`;
    # the GitHub API helper's `-D FILE` header dump, from which it reads the
    # status and quota). FAKE_NETWORK=down fails every request.
    # FAKE_COMPANIONS=unhealthy answers deprecated/yanked for packages the
    # catalog does not know; =missing 404s. FAKE_REMOTE_COMPANION=gone 404s the
    # remote companion endpoint, =dns fails its lookup, =down refuses the
    # connection. FAKE_GITHUB=ratelimit exhausts the
    # api.github.com quota for every caller; =refuse-token answers 403 with
    # quota left to *authenticated* api.github.com calls only, the way an
    # organisation that blocks the GitHub Actions app does.
    write_stub "$FAKE_BIN" curl <<'FAKE_CURL'
#!/usr/bin/env bash
source "$FAKE_LIB"
url="" out="" write_out="" dump="" bearer=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -o) out="$2"; shift 2 ;;
        -w) write_out="$2"; shift 2 ;;
        -D) dump="$2"; shift 2 ;;
        -H)
            case "$2" in "Authorization: Bearer "*) bearer="${2#Authorization: Bearer }" ;; esac
            shift 2 ;;
        --max-time|--retry|--retry-max-time) shift 2 ;;
        -*) shift ;;
        *) url="$1"; shift ;;
    esac
done
# Authenticated calls carry a marker so a test can prove the token reaches
# api.github.com and nothing else.
printf 'curl %s%s\n' "$url" "${bearer:+ [bearer]}" >> "$CALLS"
reply() {
    local code="$1" body="$2" extra_header="${3:-}"
    if [ -n "$dump" ]; then
        { printf 'HTTP/2 %s \r\n' "$code"
          [ -n "$extra_header" ] && printf '%s\r\n' "$extra_header"
          printf '\r\n'; } > "$dump"
    fi
    if [ -n "$out" ]; then printf '%s' "$body" > "$out"; else printf '%s' "$body"; fi
    [ -n "$write_out" ] && printf '%s' "$code"
    [ "$code" = "200" ]
}
unreachable() {
    [ -n "$write_out" ] && printf '000'
    exit 22
}
github_gate() {
    case "${FAKE_GITHUB:-ok}" in
        ratelimit)
            reply 403 '{"message": "API rate limit exceeded for 203.0.113.9."}' 'x-ratelimit-remaining: 0'
            return 1 ;;
        refuse-token)
            if [ -n "$bearer" ]; then
                reply 403 '{"message": "Resource not accessible by integration"}' 'x-ratelimit-remaining: 57'
                return 1
            fi ;;
    esac
    return 0
}
[ "${FAKE_NETWORK:-up}" = "down" ] && unreachable
case "$url" in
    https://mcp.example.test/mcp)
        # A remote companion: curl -sS exits 0 with any HTTP status, and
        # MCP servers answer a plain GET with 405.
        case "${FAKE_REMOTE_COMPANION:-up}" in
            gone) code=404 ;;
            dns) printf '000'; exit 6 ;;
            down) printf '000'; exit 7 ;;
            *) code=405 ;;
        esac
        [ -n "$write_out" ] && printf '%s' "$code"
        exit 0
        ;;
    *pypi.org/pypi/*/json)
        pkg="${url#*pypi.org/pypi/}"; pkg="${pkg%/json}"
        known="$(catalog_get pypi "$pkg")"
        [ -z "$known" ] && [ "${FAKE_COMPANIONS:-healthy}" = "unreachable" ] && unreachable
        if [ -z "$known" ] && [ "${FAKE_COMPANIONS:-healthy}" = "missing" ]; then reply 404 '{"message": "Not Found"}'; exit 0; fi
        yanked=false
        [ -z "$known" ] && [ "${FAKE_COMPANIONS:-healthy}" = "unhealthy" ] && yanked=true
        reply 200 "{\"info\": {\"version\": \"$(answer pypi "$pkg" 1.0.0)\"}, \"urls\": [{\"yanked\": ${yanked}}]}"
        ;;
    *registry.npmjs.org/*/latest)
        pkg="${url#*registry.npmjs.org/}"; pkg="${pkg%/latest}"; pkg="${pkg//%2F//}"
        known="$(catalog_get npm "$pkg")"
        case "$pkg" in
            @anthropic-ai/claude-code|@openai/codex|opencode-ai)
                if [ "${FAKE_ENGINE_PACKAGES:-ok}" = "deprecated" ]; then
                    reply 200 '{"version": "9.9.9", "deprecated": "this engine has moved to a new package"}'; exit 0
                fi
                ;;
        esac
        [ -z "$known" ] && [ "${FAKE_COMPANIONS:-healthy}" = "unreachable" ] && unreachable
        if [ -z "$known" ] && [ "${FAKE_COMPANIONS:-healthy}" = "missing" ]; then reply 404 '{"error": "Not found"}'; exit 0; fi
        if [ -z "$known" ] && [ "${FAKE_COMPANIONS:-healthy}" = "unhealthy" ]; then
            reply 200 '{"version": "1.0.0", "deprecated": "use the maintained fork instead"}'; exit
        fi
        reply 200 "{\"version\": \"$(answer npm "$pkg" 1.0.0)\"}"
        ;;
    *api.github.com/repos/*/releases/latest)
        github_gate || exit 0
        repo="${url#*api.github.com/repos/}"; repo="${repo%/releases/latest}"
        reply 200 "{\"tag_name\": \"$(answer github-release "$repo" v1.0.0)\"}"
        ;;
    *api.github.com/repos/*/commits/*)
        # A branch head. Under drift the branch has moved on: every hex digit
        # rotates, so the reply is a different commit of the same shape.
        github_gate || exit 0
        repo="${url#*api.github.com/repos/}"; repo="${repo%%/commits/*}"
        sha="$(catalog_get github-commit "$repo")"
        [ "${FAKE_DRIFT:-0}" = "1" ] && sha="$(printf '%s' "$sha" | tr '0-9a-f' '1-9a-f0')"
        reply 200 "{\"sha\": \"${sha}\"}"
        ;;
    *api.github.com/repos/*/tags*)
        github_gate || exit 0
        repo="${url#*api.github.com/repos/}"; repo="${repo%%/tags*}"
        if [ "$repo" = "aws/aws-cli" ]; then
            # The scan only accepts 2.x.y tags for the AWS CLI, so "newer"
            # has to stay inside the major.
            tag="$(catalog_get github-tags "$repo")"
            [ "${FAKE_DRIFT:-0}" = "1" ] && tag="$(bump_last "$tag")"
        else
            tag="$(answer github-tags "$repo" v1.0.0)"
        fi
        reply 200 "[{\"name\": \"${tag}\"}, {\"name\": \"nightly\"}, {\"name\": \"v0.0.1\"}]"
        ;;
    *nodejs/Release/main/schedule.json)
        major="$(answer node-lts major 24)"
        reply 200 "{\"v${major}\": {\"lts\": \"2020-10-01\", \"end\": \"2999-04-30\"}, \"v9999\": {\"lts\": \"2999-01-01\"}, \"v1\": {\"lts\": \"2010-01-01\", \"end\": \"2011-01-01\"}}"
        ;;
    *nodejs.org/dist/index.json)
        # Newest first, as upstream. Under drift the pinned major also has a
        # newer patch: the Dockerfile.cli check reports it as the pin's line.
        # FAKE_NODE_LINE=current keeps the pinned major at the pin: a newer
        # LTS major with nothing newer in the pin's own line.
        line="$(catalog_get node dist)"
        [ "${FAKE_DRIFT:-0}" = "1" ] && [ -n "$line" ] && [ "${FAKE_NODE_LINE:-newer}" != "current" ] && line="$(bump_last "$line")"
        reply 200 "[{\"version\": \"$(answer node dist v24.0.0)\"}, {\"version\": \"${line:-v24.0.0}\"}, {\"version\": \"v1.0.0\"}]"
        ;;
    *dl.k8s.io/release/stable-*.txt)
        minor="${url#*stable-}"; minor="${minor%.txt}"
        reply 200 "$(answer k8s-stable "$minor" "v${minor}.0")"
        ;;
    *endoflife.date/api/*.json)
        [ "${FAKE_ENDOFLIFE:-up}" = "down" ] && unreachable
        product="${url#*endoflife.date/api/}"; product="${product%.json}"
        cycle="$(answer endoflife "$product" 1.0)"
        # Every cycle is an LTS with its first point release out: the Ubuntu
        # check requires both, the Python/Ruby checks ignore the two fields.
        reply 200 "[{\"cycle\": \"${cycle}\", \"latest\": \"${cycle}.1\", \"lts\": true, \"releaseDate\": \"2020-01-01\", \"eol\": false}]"
        ;;
    *docs.aws.amazon.com/pcs/latest/userguide/slurm-versions.html)
        # The PCS User Guide's two version tables, built from the tree's
        # PCS_SUPPORTED_SLURM_VERSIONS: every listed version supported with a
        # far-off EOL. FAKE_DRIFT=1 adds a newer supported version;
        # FAKE_PCS_SLURM=eol brings the default's EOL inside the warning
        # window; =unsupported moves the oldest listed version to the
        # unsupported table; =no-table answers a page with no table at all.
        [ "${FAKE_PCS_SLURM:-ok}" = "no-table" ] && { reply 200 '<html><body><p>Slurm versions in AWS PCS</p></body></html>'; exit 0; }
        default="$(catalog_get pcs-slurm default)"
        oldest="$(catalog_values pcs-slurm supported | sort -V | head -1)"
        newest="$(catalog_values pcs-slurm supported | sort -V | tail -1)"
        soon="$("$REAL_PYTHON3" -c 'import datetime; d = datetime.date.today() + datetime.timedelta(days=30); print(f"{d.month}/{d.day}/{d.year}")')"
        supported="" unsupported="<tr><td>20.11</td><td>11/1/2020</td><td>5/1/2021</td><td>5/31/2022</td></tr>"
        while IFS= read -r v; do
            [ -n "$v" ] || continue
            eol="12/31/2999"
            [ "${FAKE_PCS_SLURM:-ok}" = "eol" ] && [ "$v" = "$default" ] && eol="$soon"
            if [ "${FAKE_PCS_SLURM:-ok}" = "unsupported" ] && [ "$v" = "$oldest" ]; then
                unsupported="${unsupported}<tr><td>${v}</td><td>1/1/2020</td><td>6/1/2020</td><td>6/30/2021</td></tr>"
            else
                supported="${supported}<tr><td>${v}</td><td>1/1/2020</td><td>6/1/2020</td><td>${eol}</td><td>1.0.0-1</td><td>aws-pcs-sample_ami-al2023-x86_64</td></tr>"
            fi
        done < <(catalog_values pcs-slurm supported | sort -V)
        [ "${FAKE_DRIFT:-0}" = "1" ] && supported="<tr><td>$(bump "$newest")</td><td>1/1/2026</td><td>6/1/2026</td><td>12/31/2999</td><td>1.0.0-1</td><td>aws-pcs-sample_ami-al2023-x86_64</td></tr>${supported}"
        [ "${FAKE_PCS_SLURM:-ok}" = "expiring" ] && supported="${supported}<tr><td>20.99</td><td>1/1/2020</td><td>6/1/2020</td><td>${soon}</td><td>1.0.0-1</td><td>aws-pcs-sample_ami-al2023-x86_64</td></tr>"
        reply 200 "<html><body><h2>Supported Slurm versions in AWS PCS</h2><table><tr><th>Slurm version</th><th>SchedMD release date</th><th>AWS PCS release date</th><th>AWS PCS EOL date</th><th>Minimum compatible AWS PCS agent version</th><th>Supported AWS PCS sample AMIs</th></tr>${supported}</table><h2>Unsupported Slurm versions in AWS PCS</h2><table><tr><th>Slurm version</th><th>SchedMD release date</th><th>AWS PCS release date</th><th>AWS PCS EOL date</th></tr>${unsupported}</table></body></html>"
        ;;
    *raw.githubusercontent.com/aws/sagemaker-hyperpod-cli/*/helm_chart/*)
        # The HyperPod team's chart, rebuilt from the tree's own copy: the two
        # DaemonSets' instance-type lists (a Helm template no YAML parser
        # accepts, as upstream), the default image tag in _helpers.tpl and the
        # readme's Region list. FAKE_DRIFT=1 adds one type to each list (the
        # first entry, one generation newer), bumps the tag and adds a Region;
        # FAKE_HMA=retire drops the first type of each list instead;
        # =account-moved changes the first Region's account; =region-dropped
        # leaves the last Region out of the readme; =no-lists answers a
        # template without the affinities; =fail refuses every file.
        [ "${FAKE_HMA:-ok}" = "fail" ] && { reply 404 ''; exit 22; }
        hma_daemonset() {
            local name="$1" first=1 body
            body="---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: ${name}
  namespace: {{ .Values.namespace }}
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
"
            if [ "${FAKE_HMA:-ok}" = "no-lists" ]; then
                body="${body}                  - key: gco.aws/capacity-provider
                    operator: Exists
"
            else
                body="${body}                  - key: node.kubernetes.io/instance-type
                    operator: In
                    values:
"
            fi
            while IFS= read -r itype; do
                [ "${FAKE_HMA:-ok}" = "no-lists" ] && break
                [ -n "$itype" ] || continue
                if [ "$first" -eq 1 ]; then
                    first=0
                    [ "${FAKE_HMA:-ok}" = "retire" ] && continue
                    [ "${FAKE_DRIFT:-0}" = "1" ] && body="${body}                      - $(bump "$itype")
"
                fi
                body="${body}                      - ${itype}
"
            done < <(catalog_values hma-type "$name")
            body="${body}      containers:
        - name: ${name}
          image: {{ include \"health-monitoring-agent.imageUri\" . }}
"
            printf '%s' "$body"
        }
        case "$url" in
            *templates/health-monitoring-agent.yaml)
                reply 200 "$(hma_daemonset health-monitoring-agent; hma_daemonset health-monitoring-agent-non-nvidia)" ;;
            *templates/_helpers.tpl)
                reply 200 "{{- define \"health-monitoring-agent.imageUri\" -}}
{{- \$imageTag := .Values.imageTag | default \"$(answer hma-tag default 1.0.0.0_1.0.0.0)\" -}}
{{- end }}" ;;
            *readme.md)
                tag="$(catalog_get hma-tag default)"
                rows="- **Supported Regions and their ECR URIs**:
"
                first=1
                last_region="$(grep '^hma-region|' "$FAKE_CATALOG" | tail -1 | cut -d'|' -f2)"
                while IFS='|' read -r region account; do
                    [ -n "$region" ] || continue
                    [ "${FAKE_HMA:-ok}" = "region-dropped" ] && [ "$region" = "$last_region" ] && continue
                    if [ "$first" -eq 1 ]; then
                        first=0
                        [ "${FAKE_HMA:-ok}" = "account-moved" ] && account="999999999999"
                    fi
                    rows="${rows}  ${region} (Some Region):      ${account}.dkr.ecr.${region}.amazonaws.com/hyperpod-health-monitoring-agent:${tag}
"
                done < <(grep '^hma-region|' "$FAKE_CATALOG" | cut -d'|' -f2-)
                [ "${FAKE_DRIFT:-0}" = "1" ] && rows="${rows}  eu-south-2 (Europe (Spain)):      111122223333.dkr.ecr.eu-south-2.amazonaws.com/hyperpod-health-monitoring-agent:${tag}
"
                reply 200 "$rows" ;;
            *) reply 404 ''; exit 22 ;;
        esac
        ;;
    *) reply 404 ''; exit 0 ;;
esac
FAKE_CURL

    # aws: the credential probe and the lookups, answered from the tree's
    # own pins. FAKE_AWS=none removes the credentials; the per-section switches
    # provoke each lookup's failure branch.
    write_stub "$FAKE_BIN" aws <<'FAKE_AWS'
#!/usr/bin/env bash
source "$FAKE_LIB"
printf 'aws %s\n' "$*" >> "$CALLS"
case "${1:-} ${2:-}" in
    "sts get-caller-identity")
        [ "${FAKE_AWS:-ok}" = "none" ] && exit 255
        echo '{"Account": "123456789012"}'
        ;;
    "eks describe-addon-versions")
        [ "${FAKE_AWS_ADDON:-ok}" = "invalid" ] && { echo "None"; exit 0; }
        name="" minor="" query=""
        while [ "$#" -gt 0 ]; do
            case "$1" in --addon-name) name="$2" ;; --kubernetes-version) minor="$2" ;; --query) query="$2" ;; esac
            shift
        done
        if [[ "$query" == *"addonVersions[]"* ]]; then
            # The list form, which the EKS version section asks of vpc-cni and
            # coredns at the minor a HyperPod Region runs: every build EKS
            # publishes for that minor, newest first, tab-separated as
            # ``--output text`` prints a list. The pin is published unless
            # FAKE_ADDON_MINOR=unpublished; =fail refuses the read.
            [ "${FAKE_ADDON_MINOR:-ok}" = "fail" ] && { echo "An error occurred (AccessDeniedException) when calling the DescribeAddonVersions operation" >&2; exit 254; }
            pin="$(catalog_get eks-addon "$name")"
            if [ "${FAKE_ADDON_MINOR:-ok}" = "unpublished" ]; then
                printf '%s\n' "$(bump "$pin")"
            else
                printf '%s\t%s\n' "$(bump "$pin")" "$pin"
            fi
            exit 0
        fi
        if [ "$name" = "kube-proxy" ]; then
            # EKS publishes kube-proxy per minor: the tree's pin for the minor
            # asked about (a minor it never pinned gets a build of its own).
            answer kube-proxy "$minor" "v${minor}.0-eksbuild.1"; echo
        else
            answer eks-addon "$name" "v1.0.0-eksbuild.1"; echo
        fi
        ;;
    "eks describe-cluster-versions")
        case "${FAKE_AWS_K8S:-ok}" in
            fail) echo "An error occurred (AccessDeniedException) when calling DescribeClusterVersions" >&2; exit 254 ;;
            empty) echo '{"clusterVersions": []}' ;;
            *)
                # Standard support spans the pinned minor and the two before
                # it, as EKS keeps about fourteen months of minors there.
                current="$(catalog_get k8s current)"
                latest="$(answer k8s current 1.37)"
                older=""
                if [[ "$current" =~ ^([0-9]+)\.([0-9]+)$ ]]; then
                    older=", {\"clusterVersion\": \"${BASH_REMATCH[1]}.$((BASH_REMATCH[2] - 1))\", \"endOfStandardSupportDate\": \"2026-09-15T00:00:00+00:00\"}, {\"clusterVersion\": \"${BASH_REMATCH[1]}.$((BASH_REMATCH[2] - 2))\", \"endOfStandardSupportDate\": \"2026-05-15T00:00:00+00:00\"}"
                fi
                printf '{"clusterVersions": [{"clusterVersion": "%s", "endOfStandardSupportDate": "2027-01-15T00:00:00+00:00"}, {"clusterVersion": "%s", "endOfStandardSupportDate": "2028-01-15T00:00:00+00:00"}%s]}\n' "$current" "$latest" "$older"
                ;;
        esac
        ;;
    "rds describe-db-engine-versions")
        [ "${FAKE_AWS_AURORA:-ok}" = "invalid" ] && { echo "unavailable"; exit 0; }
        printf '%s\t%s\n' "$(catalog_get aurora current)" "$(answer aurora current 17.0)"
        ;;
    "elasticache describe-cache-engine-versions")
        # Every Valkey release ElastiCache offers, oldest first and
        # tab-separated as ``--output text`` prints a list: an older major and
        # two minors of the pinned one, then the next major under FAKE_DRIFT=1.
        [ "${FAKE_AWS_VALKEY:-ok}" = "invalid" ] && { echo "None"; exit 0; }
        current="$(catalog_get valkey current)"
        versions="7.2\t${current}.0\t${current}.1"
        [ "${FAKE_DRIFT:-0}" = "1" ] && versions="${versions}\t$(bump "$current").0"
        printf '%b\n' "$versions"
        ;;
    "emr list-release-labels")
        # Two pages, as the real API answers: the classic emr-N.x.y labels
        # first, the AWS runtime for Apache Spark labels (emr-spark-N.x.y) on
        # the last page. A one-page scan never sees the second family.
        current="$(catalog_get emr current)"
        token=""
        while [ "$#" -gt 0 ]; do [ "$1" = "--next-token" ] && token="$2"; shift; done
        case "${FAKE_AWS_EMR:-ok}:${token}" in
            empty:*) exit 0 ;;
            unparseable:) echo '{"ReleaseLabels": ["emr-preview", "emr-spark-8.0-preview"]}' ;;
            *:)
                labels="\"$current\", \"emr-7.0.0-preview\""
                if [ "${FAKE_DRIFT:-0}" = "1" ] && [ "${FAKE_EMR_DRIFT:-patch}" = "patch" ]; then
                    labels="$labels, \"$(bump_last "$current")\""
                fi
                printf '{"ReleaseLabels": [%s], "NextToken": "emr-page-two"}\n' "$labels"
                ;;
            *:emr-page-two)
                # The newer major lives in the Spark-runtime family, after the
                # classic labels; its version is the pin's with the major bumped.
                labels="\"emr-5.9.0\""
                if [ "${FAKE_DRIFT:-0}" = "1" ]; then
                    bumped="$(bump "$current")"; bumped="${bumped#emr-}"; bumped="${bumped#spark-}"
                    labels="$labels, \"emr-spark-${bumped}\""
                fi
                printf '{"ReleaseLabels": [%s]}\n' "$labels"
                ;;
        esac
        ;;
    "bedrock list-inference-profiles")
        [ "${FAKE_AWS_BEDROCK:-ok}" = "empty" ] && { echo '{"inferenceProfileSummaries": []}'; exit 0; }
        printf '{"inferenceProfileSummaries": ['
        first=1
        while IFS= read -r pid; do
            [ -n "$pid" ] || continue
            [ "$first" -eq 1 ] || printf ','
            first=0
            printf '{"inferenceProfileId": "%s", "status": "ACTIVE"}' "$pid"
            [ "${FAKE_DRIFT:-0}" = "1" ] && printf ',{"inferenceProfileId": "%s", "status": "ACTIVE"},{"inferenceProfileId": "%s", "status": "LEGACY"}' "$(bump "$pid")" "$(bump "$(bump "$pid")")"
        done < <(catalog_values bedrock-profile | sort -u)
        printf ']}\n'
        ;;
    "bedrock list-foundation-models")
        [ "${FAKE_AWS_BEDROCK:-ok}" = "empty" ] && { echo '{"modelSummaries": []}'; exit 0; }
        printf '{"modelSummaries": ['
        first=1
        while IFS= read -r mid; do
            [ -n "$mid" ] || continue
            [ "$first" -eq 1 ] || printf ','
            first=0
            printf '{"modelId": "%s", "modelLifecycle": {"status": "ACTIVE"}}' "$mid"
            [ "${FAKE_DRIFT:-0}" = "1" ] && printf ',{"modelId": "%s", "modelLifecycle": {"status": "ACTIVE"}}' "$(bump "$mid")"
        done < <(catalog_values bedrock-embedding | sort -u)
        printf ']}\n'
        ;;
    "s3api list-objects-v2")
        # The public aws-pcs-repo bucket: every pinned lifecycle script as
        # its immutable object, its .sha256 sidecar and the moving -v1-latest
        # alias. Under drift a patch newer (or, with FAKE_PCS_DRIFT=major, a
        # new major) sits beside it. FAKE_AWS_PCS=fail refuses the listing,
        # =empty answers an empty prefix, =aliases-only lists only the aliases.
        [ "${FAKE_AWS_PCS:-ok}" = "fail" ] && { echo "An error occurred (AccessDenied) when calling the ListObjectsV2 operation" >&2; exit 254; }
        [ "${FAKE_AWS_PCS:-ok}" = "empty" ] && { echo "null"; exit 0; }
        prefix=""
        while [ "$#" -gt 0 ]; do [ "$1" = "--prefix" ] && prefix="$2"; shift; done
        keys=()
        while IFS='|' read -r base version; do
            [ -n "$base" ] || continue
            keys+=("${prefix}${base}-v1-latest.sh" "${prefix}${base}-v1-latest.sha256")
            [ "${FAKE_AWS_PCS:-ok}" = "aliases-only" ] && continue
            keys+=("${prefix}${base}-v${version}.sh" "${prefix}${base}-v${version}.sha256")
            if [ "${FAKE_DRIFT:-0}" = "1" ]; then
                if [ "${FAKE_PCS_DRIFT:-patch}" = "major" ]; then
                    keys+=("${prefix}${base}-v$(bump "$version").sh")
                else
                    keys+=("${prefix}${base}-v$(bump_last "$version").sh")
                fi
            fi
        done < <(grep '^pcs-script|' "$FAKE_CATALOG" | cut -d'|' -f2-)
        json_list "${keys[@]+"${keys[@]}"}"; echo
        ;;
    "ssm get-parameters-by-path")
        path=""
        while [ "$#" -gt 0 ]; do [ "$1" = "--path" ] && path="$2"; shift; done
        case "$path" in
            /aws/service/global-infrastructure/regions)
                # The public Region list: one parameter per Region whose value
                # is the code, every Region the fixture's coordinate table
                # knows, plus a Region the table lacks under FAKE_DRIFT=1
                # (ap-southeast-7, so the finding carries its long name and
                # geolocation from the subtree arm below). FAKE_REGION_LIST=fail
                # refuses the read; =empty answers no Regions; =stale answers
                # the list without us-west-2, so the table holds a code the
                # public list does not.
                [ "${FAKE_REGION_LIST:-ok}" = "fail" ] && { echo "An error occurred (AccessDeniedException) when calling the GetParametersByPath operation" >&2; exit 254; }
                [ "${FAKE_REGION_LIST:-ok}" = "empty" ] && { echo "[]"; exit 0; }
                codes=()
                while IFS= read -r code; do
                    [ -n "$code" ] || continue
                    [ "${FAKE_REGION_LIST:-ok}" = "stale" ] && [ "$code" = "us-west-2" ] && continue
                    codes+=("$code")
                done < <(catalog_values region code)
                [ "${FAKE_DRIFT:-0}" = "1" ] && codes+=("ap-southeast-7")
                json_list "${codes[@]+"${codes[@]}"}"; echo
                ;;
            /aws/service/global-infrastructure/regions/*)
                # One Region's leaves, as [Name, Value] pairs: the long name
                # and ISO geolocation the finding quotes. FAKE_REGION_DETAILS=fail
                # refuses the read, so the finding falls back to "unknown".
                [ "${FAKE_REGION_DETAILS:-ok}" = "fail" ] && { echo "An error occurred (ThrottlingException) when calling the GetParametersByPath operation" >&2; exit 254; }
                printf '[["%s/longName","Asia Pacific (Thailand)"],["%s/geolocationCountry","TH"],["%s/geolocationRegion","TH-10"],["%s/partition","aws"]]\n' "$path" "$path" "$path" "$path"
                ;;
            /aws/service/sagemaker-hyperpod/ami/*)
                # The public HyperPod node AMI tree: an EKS leaf per minor
                # HyperPod supports — cdk.json's minor and the two before it,
                # plus the next minor under drift (HyperPod ahead of cdk.json)
                # — beside the Slurm leaf. FAKE_HYPERPOD_AMI=trailing stops
                # one minor short of cdk.json's; =unpinned stops two short, at
                # a minor the fixture pins no kube-proxy build for; =empty
                # answers an empty tree; =fail refuses the read.
                [ "${FAKE_HYPERPOD_AMI:-ok}" = "fail" ] && { echo "An error occurred (AccessDeniedException) when calling the GetParametersByPath operation" >&2; exit 254; }
                [ "${FAKE_HYPERPOD_AMI:-ok}" = "empty" ] && { echo "[]"; exit 0; }
                current="$(catalog_get k8s current)"
                names=("${path}/slurm-amazon-linux-2023/latest/ami-id")
                if [[ "$current" =~ ^([0-9]+)\.([0-9]+)$ ]]; then
                    major="${BASH_REMATCH[1]}"; minor="${BASH_REMATCH[2]}"
                    names+=("${path}/eks-${major}.$((minor - 2))-amazon-linux-2023/latest/ami-id")
                    [ "${FAKE_HYPERPOD_AMI:-ok}" = "unpinned" ] || names+=("${path}/eks-${major}.$((minor - 1))-amazon-linux-2023/latest/ami-id")
                    case "${FAKE_HYPERPOD_AMI:-ok}" in
                        trailing|unpinned) ;;
                        *)
                            names+=("${path}/eks-${current}-amazon-linux-2/latest/ami-id" "${path}/eks-${current}-amazon-linux-2023/latest/ami-id")
                            [ "${FAKE_DRIFT:-0}" = "1" ] && names+=("${path}/eks-$(bump "$current")-amazon-linux-2023/latest/ami-id")
                            ;;
                    esac
                fi
                json_list "${names[@]}"; echo
                ;;
            *)
                # The public /aws/service/pcs/ami tree: the pinned DLAMI base
                # for both architectures, plus a newer base of the same OS
                # line under drift.
                [ "${FAKE_AWS_PCS_AMI:-ok}" = "fail" ] && { echo "An error occurred (AccessDeniedException) when calling the GetParametersByPath operation" >&2; exit 254; }
                family="$(catalog_get pcs-ami dlami)"
                names=("/aws/service/pcs/ami/${family}/x86_64/latest/ami-id" "/aws/service/pcs/ami/${family}/arm64/latest/ami-id")
                [ "${FAKE_DRIFT:-0}" = "1" ] && names+=("/aws/service/pcs/ami/$(bump "$family")/x86_64/latest/ami-id")
                json_list "${names[@]}"; echo
                ;;
        esac
        ;;
    "ec2 describe-images")
        # Amazon's PCS sample AMIs: the pinned OS base for both architectures,
        # plus a newer release of the same OS under drift.
        [ "${FAKE_AWS_PCS_AMI:-ok}" = "fail" ] && { echo "An error occurred (UnauthorizedOperation) when calling the DescribeImages operation" >&2; exit 254; }
        family="$(catalog_get pcs-ami sample)"
        names=("aws-pcs-sample_ami-${family}-x86_64-2026-01-01T00-00-00.000Z" "aws-pcs-sample_ami-${family}-arm64-2026-01-01T00-00-00.000Z")
        [ "${FAKE_DRIFT:-0}" = "1" ] && names+=("aws-pcs-sample_ami-$(bump "$family")-x86_64-2026-06-01T00-00-00.000Z")
        json_list "${names[@]}"; echo
        ;;
    *) exit 0 ;;
esac
FAKE_AWS

    # skopeo: the tag list of every image the tree pins (plus newer tags under
    # drift) and a stand-in manifest for the digest check.
    write_stub "$FAKE_BIN" skopeo <<'FAKE_SKOPEO'
#!/usr/bin/env bash
source "$FAKE_LIB"
printf 'skopeo %s\n' "$*" >> "$CALLS"
[ "${FAKE_NETWORK:-up}" = "down" ] && exit 1
argv="$*"
case "${1:-}" in
    list-tags)
        ref="${argv##*docker://}"
        # FAKE_SKOPEO=unlisted: the registry answers, but with a tag list
        # that no longer carries the pinned tag and offers nothing newer.
        # FAKE_SKOPEO=fail: the registry does not answer at all.
        [ "${FAKE_SKOPEO:-ok}" = "unlisted" ] && { echo '{"Tags": ["0.0.1"]}'; exit 0; }
        [ "${FAKE_SKOPEO:-ok}" = "fail" ] && exit 1
        tags=()
        while IFS= read -r tag; do
            [ -n "$tag" ] || continue
            tags+=("$tag")
            # Under drift both a new major and a new patch exist: the image
            # sweep picks the newest same-variant tag, the kind node check
            # only looks inside the pinned minor.
            [ "${FAKE_DRIFT:-0}" = "1" ] && tags+=("$(bump "$tag")" "$(bump_last "$tag")")
            # ...and an Ubuntu-variant tag is also published on the next
            # Ubuntu base, which is what the Ubuntu LTS check looks for.
            case "$tag" in
                *-ubuntu[0-9][0-9].[0-9][0-9])
                    [ "${FAKE_DRIFT:-0}" = "1" ] && tags+=("${tag%-ubuntu*}-ubuntu$(bump "${tag##*-ubuntu}")") ;;
            esac
        done < <(catalog_values image "$ref" | sort -u)
        printf '{"Tags": %s}\n' "$(json_list "${tags[@]+"${tags[@]}"}")"
        ;;
    inspect)
        ref="${argv##*docker://}"
        printf 'FAKE-MANIFEST %s\n' "$ref"
        ;;
esac
FAKE_SKOPEO
    # sha256sum: a stand-in manifest hashes to the digest the tree committed
    # for that tag (or, under drift, to a different one); anything else is
    # hashed for real.
    write_stub "$FAKE_BIN" sha256sum <<'FAKE_SHA256SUM'
#!/usr/bin/env bash
source "$FAKE_LIB"
file="${!#}"
if [ -f "$file" ] && [ "$(head -c 14 "$file" 2>/dev/null)" = "FAKE-MANIFEST " ]; then
    ref="$(sed -n '1s/^FAKE-MANIFEST //p' "$file")"
    digest="$(catalog_get digest "$ref")"
    [ -n "$digest" ] || digest="3333333333333333333333333333333333333333333333333333333333333333"
    [ "${FAKE_DRIFT:-0}" = "1" ] && digest="4444${digest#????}"
    printf '%s  %s\n' "$digest" "$file"
    exit 0
fi
exec "$REAL_SHA256SUM" "$@"
FAKE_SHA256SUM

    # helm: repository refresh, index search and OCI chart inspection.
    write_stub "$FAKE_BIN" helm <<'FAKE_HELM'
#!/usr/bin/env bash
source "$FAKE_LIB"
printf 'helm %s\n' "$*" >> "$CALLS"
case "${1:-} ${2:-}" in
    "repo add") [ "${FAKE_NETWORK:-up}" = "down" ] && exit 1; exit 0 ;;
    "search repo")
        version="$(answer helm "$3")"
        if [ -n "$version" ]; then printf '[{"version": "%s"}]\n' "$version"; else echo '[]'; fi
        ;;
    "show chart")
        [ "${FAKE_HELM:-ok}" = "oci-fails" ] && exit 1
        version="$(answer helm-oci "$3")"
        [ -n "$version" ] && printf 'apiVersion: v2\nversion: %s\n' "$version"
        ;;
esac
FAKE_HELM

    # pip: the editable install and the outdated listing. FAKE_PIP=install-fails
    # | list-fails | malformed; under drift every direct dependency is outdated.
    write_stub "$FAKE_BIN" pip <<'FAKE_PIP'
#!/usr/bin/env bash
source "$FAKE_LIB"
printf 'pip %s\n' "$*" >> "$CALLS"
case "${1:-}" in
    install) [ "${FAKE_PIP:-ok}" = "install-fails" ] && exit 1; exit 0 ;;
    list)
        case "${FAKE_PIP:-ok}" in
            list-fails) exit 1 ;;
            malformed) echo "not json"; exit 0 ;;
        esac
        if [ "${FAKE_DRIFT:-0}" != "1" ]; then echo "[]"; exit 0; fi
        printf '['
        first=1
        while IFS='|' read -r kind name version; do
            [ "$kind" = "pydep" ] || continue
            [ "$first" -eq 1 ] || printf ','
            first=0
            printf '{"name": "%s", "version": "%s", "latest_version": "%s"}' "$name" "$version" "$(bump "$version")"
        done < "$FAKE_CATALOG"
        # A transitive that is not a direct pin must be filtered out.
        [ "$first" -eq 1 ] || printf ','
        printf '{"name": "some-transitive", "version": "1.0.0", "latest_version": "2.0.0"}]\n'
        ;;
esac
FAKE_PIP

    # python3: the two helper programs the scan runs and the aws-cdk probes
    # are answered here; everything else — the library's own extractors, the
    # scan's inline scripts — runs on the real interpreter, with the project
    # package shadowed (see setup) so only the tree under scan can supply it.
    write_stub "$FAKE_BIN" python3 <<'FAKE_PYTHON'
#!/usr/bin/env bash
source "$FAKE_LIB"
export PYTHONPATH="$FAKE_PYSHADOW${PYTHONPATH:+:$PYTHONPATH}"
case "${1:-}" in
    *check_runai_api_contract.py)
        case "${FAKE_RUNAI_API:-current}" in
            fail) exit 2 ;;
            drift) echo "2.27|GET /api/v1/nodes|response field nodes[].gpuInfo.gpuType missing|update cli/capacity/runai.py and gco/config/runai_api_contract.json" ;;
        esac
        exit 0
        ;;
    *check_runner_images.py)
        case "${FAKE_RUNNER_IMAGES:-current}" in
            fail) exit 2 ;;
            drift)
                [ "${3:-}" = "rows" ] && echo "ubuntu-latest|ubuntu-22.04|ubuntu-24.04"
                [ "${3:-}" = "notes" ] && echo "macos-15|macos-15|macos-26"
                ;;
            *) [ "${3:-}" = "notes" ] && echo "ubuntu-latest|ubuntu-24.04|ubuntu-26.04" ;;
        esac
        exit 0
        ;;
    *check_version_pins.py)
        # The real checker runs against the tree under scan; FAKE_VERSION_PINS=fail
        # is the checker itself failing, which must leave the scan incomplete.
        if [ "${FAKE_VERSION_PINS:-real}" = "fail" ]; then
            echo "Traceback (most recent call last): yaml not importable" >&2
            exit 1
        fi
        ;;
    *accelerator_catalog.py)
        out="" summary=0
        while [ "$#" -gt 0 ]; do
            case "$1" in --output|--report) out="$2"; shift 2 ;; --json-summary) summary=1; shift ;; *) shift ;; esac
        done
        case "${FAKE_ACCELERATOR:-clean}" in
            clean)
                [ -n "$out" ] && : > "$out"
                [ "$summary" -eq 1 ] && echo '{"status": "current", "drift_count": 0}'
                exit 0 ;;
            drift)
                [ -n "$out" ] && printf '## Findings\n\n### Retire p2 from the GPU pool\n\n### Add p6 to the watch list\n' > "$out"
                [ "$summary" -eq 1 ] && echo '{"status": "drift", "drift_count": 2}'
                exit 1 ;;
            drift-unparseable)
                [ -n "$out" ] && printf 'drift, but no headings\n' > "$out"
                [ "$summary" -eq 1 ] && echo '{"status": "drift", "drift_count": 2}'
                exit 1 ;;
            inconsistent)
                [ "$summary" -eq 1 ] && echo '{"status": "drift", "drift_count": 2}'
                exit 0 ;;
            malformed)
                [ "$summary" -eq 1 ] && echo 'not json'
                exit 0 ;;
            error)
                echo "boto3 is not installed" >&2
                exit 2 ;;
        esac
        ;;
    -c)
        case "${2:-}" in
            "import aws_cdk") [ "${FAKE_AWS_CDK:-absent}" = "present" ] && exit 0; exit 1 ;;
            *"e.get('name', '')"*)
                # The scan's own outdated-package filter; FAKE_PIP_FILTER=fail
                # is a broken interpreter, the one way that filter can fail.
                [ "${FAKE_PIP_FILTER:-ok}" = "fail" ] && exit 1
                ;;
            *"ECR_LIBRARY = 'docker/library/'"*)
                # merge_image_spellings; FAKE_MERGE_SPELLINGS=fail is that
                # inline script failing.
                [ "${FAKE_MERGE_SPELLINGS:-ok}" = "fail" ] && exit 1
                ;;
            *"from aws_cdk import aws_lambda"*)
                case "${2:-}" in
                    *PYTHON_*) answer cdk-enum LAMBDA_PYTHON_RUNTIME; echo ;;
                    *NODEJS_*) answer cdk-enum LAMBDA_NODEJS_RUNTIME; echo ;;
                esac
                exit 0 ;;
        esac
        ;;
esac
exec "$REAL_PYTHON3" "$@"
FAKE_PYTHON
}

# build_catalog <root> — record the pins of the tree at <root> in $FAKE_CATALOG,
# using the scan's own extractors (this test process has the library sourced).
build_catalog() {
    (
        cd "$1" || exit 1
        {
            list_npm_package_dirs . | while IFS= read -r dir; do
                [ -n "$dir" ] || continue
                extract_npm_direct_pins "$dir/package.json" | sed 's/^/npm|/'
            done
            extract_dockerfile_pins Dockerfile.cli | while IFS='|' read -r name value; do
                case "$name" in
                    NPM_VERSION) echo "npm|npm|$value" ;;
                    CDK_VERSION) echo "npm|aws-cdk|$value" ;;
                    NODE_VERSION) echo "node|dist|$value"; echo "node-lts|major|$(printf '%s' "${value#v}" | cut -d. -f1)" ;;
                    KUBECTL_VERSION) echo "k8s-stable|$(printf '%s' "${value#v}" | cut -d. -f1-2)|$value" ;;
                    AWSCLI_VERSION) echo "github-tags|aws/aws-cli|$value" ;;
                    DOCKER_VERSION) echo "github-release|moby/moby|docker-v$value" ;;
                    BUILDX_VERSION) echo "github-release|docker/buildx|$value" ;;
                    UV_VERSION) echo "github-release|astral-sh/uv|$value" ;;
                    SESSION_MANAGER_PLUGIN_VERSION) echo "github-release|aws/session-manager-plugin|$value" ;;
                    PIP_VERSION) echo "pypi|pip|$value" ;;
                esac
            done
            echo "npm|@anthropic-ai/claude-code|$(extract_claude_code_pin cli/autopilot.py)"
            echo "npm|@openai/codex|$(extract_codex_pin cli/autopilot.py)"
            echo "npm|opencode-ai|$(extract_opencode_pin cli/autopilot.py)"
            extract_build_system_pins pyproject.toml | while IFS='|' read -r name version _raw; do
                [ -n "$version" ] && echo "pypi|$name|$version"
            done
            python3 - <<'PY'
import re, tomllib
try:
    data = tomllib.load(open("pyproject.toml", "rb"))
except Exception:
    raise SystemExit(0)
project = data.get("project", {}) or {}
specs = list(project.get("dependencies", []) or [])
for group in (project.get("optional-dependencies") or {}).values():
    specs.extend(group or [])
for spec in specs:
    m = re.search(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*==\s*([^\s;]+)", spec)
    if m:
        print(f"pydep|{re.sub(r'[-_.]+', '-', m.group(1)).lower()}|{m.group(2)}")
PY
            echo "github-release|aquasecurity/trivy|$(extract_install_trivy_pin .github/actions/install-trivy/action.yml)"
            echo "github-release|rhysd/actionlint|$(extract_workflow_env_pin ACTIONLINT_VERSION | head -1)"
            echo "github-release|pypa/pip-audit|v$(extract_workflow_env_pin PIP_AUDIT_VERSION | head -1)"
            echo "github-release|aws-cloudformation/cfn-lint|v$(extract_workflow_env_pin CFN_LINT_VERSION | head -1)"
            echo "github-release|helm/helm|$(extract_helm_installer_pins lambda/helm-installer/Dockerfile | awk -F'|' '$1=="HELM_VERSION"{print $2}')"
            installer_kubectl="$(extract_helm_installer_pins lambda/helm-installer/Dockerfile | awk -F'|' '$1=="KUBECTL_VERSION"{print $2}')"
            [ -n "$installer_kubectl" ] && echo "k8s-stable|$(printf '%s' "${installer_kubectl#v}" | cut -d. -f1-2)|$installer_kubectl"
            echo "github-release|yannh/kubeconform|$(extract_workflow_env_pin KUBECONFORM_VERSION | head -1)"
            echo "github-release|kubernetes-sigs/metrics-server|$(extract_workflow_env_pin METRICS_SERVER_VERSION | head -1)"
            echo "github-release|projectcalico/calico|$(extract_workflow_env_pin CALICO_VERSION | head -1)"
            echo "github-release|crossplane-contrib/function-go-templating|$(extract_crossplane_function_pin lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml function-go-templating | head -1)"
            echo "github-release|kubernetes-sigs/kind|$(extract_kind_pins .github/workflows/integration-tests.yml | awk -F'|' '$1=="kind"{print $2}' | head -1)"
            echo "github-commit|datreeio/CRDs-catalog|$(extract_python_string_constant CRD_CATALOG_COMMIT .github/scripts/validate_k8s_manifests.py)"
            kind_node="$(extract_kind_pins .github/workflows/integration-tests.yml | awk -F'|' '$1=="kind-node"{print $2}' | head -1)"
            # Tag and digest: the tag half is a registry tag like any other image's;
            # the digest half is recorded below with the other committed digests.
            kind_node_tagged="${kind_node%%@sha256:*}"
            [ -n "$kind_node_tagged" ] && echo "image|docker.io/${kind_node_tagged%%:*}|${kind_node_tagged##*:}"
            extract_precommit_hooks .pre-commit-config.yaml | while IFS='|' read -r repo rev; do
                repo="${repo%.git}"; repo="${repo%/}"
                echo "github-tags|${repo#https://github.com/}|$rev"
            done
            echo "endoflife|python|$(extract_constant_value LAMBDA_PYTHON_RUNTIME | sed -E 's/^PYTHON_([0-9]+)_([0-9]+)$/\1.\2/')"
            ruby_pin="$(read_ruby_version_pin .ruby-version)"
            [ -n "$ruby_pin" ] && echo "endoflife|ruby|$(printf '%s' "$ruby_pin" | cut -d. -f1-2)"
            echo "endoflife|ubuntu|$(ubuntu_variant_release "$(extract_python_string_constant SLURM_IMAGE_TAG gco/slurm_config.py)")"
            # The image sweep the scan performs, source for source.
            {
                grep -rhoE "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+" .github/workflows 2>/dev/null | sed 's/image: //'
                grep -rhoE "[a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+" .github/workflows 2>/dev/null \
                    | grep -E '^(alpine|hadolint|koalaman|semgrep|bridgecrew|checkmarx|trufflesecurity|zricethezav|aquasec|bats|python):' | sed 's/[[:space:]]*$//'
                grep -rhoE "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+" lambda/kubectl-applier-simple/manifests/ examples/ scripts/live_release_validation/manifests/ 2>/dev/null \
                    | grep -v '{{' | sed 's/image: //'
                extract_chart_value_images lambda/helm-installer/charts.yaml
                extract_default_images gco/stacks/default_images.json
                extract_python_string_constant AWS_CLI_IMAGE gco/services/inference_monitor_deployments.py | sed 's/@sha256:.*//'
                extract_python_string_constant ENDPOINT_TLS_PROXY_IMAGE gco/services/inference_monitor_tls.py | sed 's/@sha256:.*//'
                grep -rhoE "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}" scripts/live_release_validation/manifests/ 2>/dev/null \
                    | sed 's/^image: //; s/@sha256:.*//'
                grep -rhoE "[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}" .github/workflows 2>/dev/null \
                    | grep -v '^kindest/node:' | sed 's/@sha256:.*//'
            } | sort -u | while IFS= read -r img; do
                [ -n "$img" ] || continue
                parsed="$(parse_image_registry "${img%%:*}")"
                echo "image|${parsed%%|*}/${parsed#*|}|${img#*:}"
            done
            {
                extract_python_string_constant AWS_CLI_IMAGE gco/services/inference_monitor_deployments.py
                extract_python_string_constant ENDPOINT_TLS_PROXY_IMAGE gco/services/inference_monitor_tls.py
                grep -rhoE "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}" scripts/live_release_validation/manifests/ 2>/dev/null | sed 's/^image: //'
                extract_crossplane_function_packages lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml function-go-templating
                extract_kind_pins .github/workflows/integration-tests.yml | awk -F'|' '$1=="kind-node"{print $2}'
                grep -rhoE "[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}" .github/workflows 2>/dev/null
            } | sort -u | while IFS= read -r ref; do
                case "$ref" in *@sha256:*) echo "digest|${ref%@sha256:*}|${ref##*@sha256:}" ;; esac
            done
            extract_helm_charts lambda/helm-installer/charts.yaml | while IFS= read -r entry; do
                [ -n "$entry" ] || continue
                if [ "$(jq -r '.use_oci' <<<"$entry")" = "true" ]; then
                    echo "helm-oci|$(jq -r '.repo_url + "/" + .chart' <<<"$entry")|$(jq -r '.version' <<<"$entry")"
                else
                    echo "helm|$(jq -r '.name + "/" + .chart' <<<"$entry")|$(jq -r '.version' <<<"$entry")"
                fi
            done
            extract_eks_addons gco/stacks/regional_stack.py | sed 's/^/eks-addon|/'
            extract_kube_proxy_pins gco/stacks/constants.py | sed 's/^/kube-proxy|/'
            echo "k8s|current|$(extract_k8s_version cdk.json)"
            extract_aurora_versions gco/stacks/regional_stack.py | sed 's/^/aurora|current|/'
            extract_valkey_major_version gco/stacks/constants.py | sed 's/^/valkey|current|/'
            extract_region_coordinate_codes cli/dashboard/regions.py | sed 's/^/region|code|/'
            extract_emr_versions gco/stacks/constants.py | sed 's/^/emr|current|/'
            for leaf in mission_default_model_id capacity_advisor_default_model_id claude_code_default_model_id codex_default_model_id opencode_default_model_id; do
                echo "bedrock-profile|${leaf}|$(extract_default_bedrock_model cdk.json "$leaf")"
            done
            echo "bedrock-embedding|bedrock|$(extract_default_bedrock_model cdk.json embedding_model_id)"
            echo "bedrock-embedding|vector_store|$(extract_default_bedrock_model cdk.json embedding_model_id vector_store)"
            echo "cdk-enum|LAMBDA_PYTHON_RUNTIME|$(extract_constant_value LAMBDA_PYTHON_RUNTIME)"
            echo "cdk-enum|LAMBDA_NODEJS_RUNTIME|$(extract_constant_value LAMBDA_NODEJS_RUNTIME)"
            # The AWS PCS pins: each lifecycle script as base|version, the
            # supported Slurm versions and the default, the two AMI families.
            for name in PCS_MOUNT_EFS_SCRIPT PCS_MOUNT_FSX_SCRIPT PCS_CLOUDWATCH_LOGS_SCRIPT; do
                parts="$(pcs_lifecycle_script_parts "$(extract_python_string_constant "$name" gco/stacks/pcs_cluster.py)")"
                [ -n "$parts" ] && echo "pcs-script|$parts"
            done
            pcs_supported="$(extract_python_literal_constant PCS_SUPPORTED_SLURM_VERSIONS gco/pcs_config.py)"
            for v in ${pcs_supported//,/ }; do echo "pcs-slurm|supported|$v"; done
            echo "pcs-slurm|default|$(extract_python_literal_constant PCS_DEFAULTS gco/pcs_config.py managed.slurm_version)"
            echo "pcs-ami|dlami|$(pcs_dlami_family "$(extract_python_string_constant DLAMI_SSM_PARAMETER lambda/pcs-lookup/handler.py)")"
            hma_manifest=lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml
            extract_hma_instance_types "$hma_manifest" health-monitoring-agent | sed 's/^/hma-type|health-monitoring-agent|/'
            extract_hma_instance_types "$hma_manifest" health-monitoring-agent-non-nvidia | sed 's/^/hma-type|health-monitoring-agent-non-nvidia|/'
            echo "hma-tag|default|$(extract_python_string_constant HEALTH_MONITORING_AGENT_TAG gco/hyperpod_config.py)"
            extract_hma_region_accounts gco/hyperpod_config.py | sed 's/^/hma-region|/'
            echo "pcs-ami|sample|$(pcs_sample_ami_family "$(extract_python_string_constant SAMPLE_NAME_PATTERN lambda/pcs-lookup/handler.py)")"
        } | grep -v '|$' > "$FAKE_CATALOG"
    )
}

# make_consistent_checkout <dir> — a small checkout in which every pin the
# scan reads exists and agrees with its copies, so a scan against it with
# every upstream answering "current" finds nothing at all.
make_consistent_checkout() {
    local root="$1" today
    # The scan's days_since/days_until helpers compare against the local date
    # (Python's ``datetime.date.today()``), so stamp fixtures with the same
    # clock: ``date -u`` is a day ahead of a US-timezone workstation every
    # evening and would make a "0 days" expiry read as 1.
    today="$(date +%Y-%m-%d)"
    mkdir -p "$root"/{.github/workflows,.github/actions/install-trivy,.github/config,.github/scripts,gco/stacks,gco/services,cli,lambda/helm-installer,lambda/kubectl-applier-simple/manifests,lambda/pcs-lookup,examples,scripts/live_release_validation/manifests,service_images}
    cat > "$root/pyproject.toml" <<'TOML'
[build-system]
requires = ["setuptools==84.0.0"]
build-backend = "setuptools.build_meta"

[project]
name = "gco-cli"
version = "0.0.0"
dependencies = ["boto3==1.40.0"]

[project.optional-dependencies]
dev = ["ruff==0.16.5"]
TOML
    printf 'boto3==1.40.0\nruff==0.16.5\n' > "$root/requirements-lock.txt"
    printf 'boto3==1.40.0\n' > "$root/lambda/helm-installer/requirements.txt"
    cat > "$root/package.json" <<'JSON'
{"name": "tooling", "packageManager": "npm@12.0.2", "engines": {"node": ">=24"},
 "devDependencies": {"aws-cdk": "2.1140.0"}}
JSON
    printf '{}\n' > "$root/package-lock.json"
    cat > "$root/.github/dependabot.yml" <<'YAML'
version: 2
updates:
  - package-ecosystem: "npm"
    directory: "/"
    schedule:
      interval: monthly
YAML
    cat > "$root/.github/workflows/lint.yml" <<'YAML'
name: Lint
env:
  ACTIONLINT_VERSION: "1.7.12"
  PIP_AUDIT_VERSION: "2.10.1"
  CFN_LINT_VERSION: "1.61.0"
jobs:
  ruff:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@0000000000000000000000000000000000000000
        with:
          python-version: "3.14"
      - uses: astral-sh/ruff-action@0000000000000000000000000000000000000000
        with:
          version: "0.16.5"
  hadolint:
    runs-on: ubuntu-latest
    env:
      HADOLINT_IMAGE: "hadolint/hadolint:v2.14.0-debian@sha256:2222222222222222222222222222222222222222222222222222222222222222"
    steps:
      - run: docker run --rm "$HADOLINT_IMAGE" --version
YAML
    cat > "$root/.github/workflows/integration-tests.yml" <<'YAML'
name: Integration Tests
env:
  KUBECONFORM_VERSION: "0.7.0"
  METRICS_SERVER_VERSION: "v0.8.0"
  METRICS_SERVER_SHA256: "aaaa"
  CALICO_VERSION: "v3.30.0"
  CALICO_SHA256: "bbbb"
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@0000000000000000000000000000000000000000
        with:
          python-version: "3.14"
      - uses: helm/kind-action@0000000000000000000000000000000000000000
        with:
          version: "v0.33.0"
          node_image: "kindest/node:v1.37.0@sha256:6666666666666666666666666666666666666666666666666666666666666666"
      - run: docker run --rm alpine:3.24.1 true
YAML
    cat > "$root/.github/actions/install-trivy/action.yml" <<'YAML'
name: Install Trivy
inputs:
  version:
    default: "v0.74.0"
YAML
    printf 'CVE-2026-0001 exp:2999-01-01 justification\n' > "$root/.github/config/.trivyignore"
    printf 'CRD_CATALOG_COMMIT = "0123456789abcdef0123456789abcdef01234567"\n' > "$root/.github/scripts/validate_k8s_manifests.py"
    printf '# none\n' > "$root/.github/config/.pip-audit-ignore"
    printf 'GHSA-0000-0000-0000 exp:2999-06-30 justification\n' > "$root/.github/config/.npm-audit-ignore"
    cat > "$root/cdk.json" <<'JSON'
{"context": {"kubernetes_version": "1.37",
 "bedrock": {"mission_default_model_id": "global.anthropic.claude-opus-5",
             "capacity_advisor_default_model_id": "global.anthropic.claude-opus-5",
             "claude_code_default_model_id": "global.anthropic.claude-opus-5",
             "codex_default_model_id": "global.openai.gpt-5.6-sol",
             "opencode_default_model_id": "global.moonshotai.kimi-k3",
             "embedding_model_id": "amazon.titan-embed-text-v2:0"},
 "vector_store": {"embedding_model_id": "amazon.titan-embed-text-v2:0"}}}
JSON
    # Importable as well as readable: the catalog build imports it from the
    # fixture tree, the scan under test reads it (gco shadowed) as text.
    cat > "$root/gco/stacks/constants.py" <<'PY'
from collections.abc import Mapping
from types import MappingProxyType

EKS_ADDON_POD_IDENTITY_AGENT = "v1.4.0-eksbuild.1"
EKS_ADDON_METRICS_SERVER = "v0.9.0-eksbuild.7"
EKS_ADDON_EFS_CSI_DRIVER = "v3.4.2-eksbuild.1"
EKS_ADDON_CLOUDWATCH_OBSERVABILITY = "v6.6.0-eksbuild.1"
EKS_ADDON_FSX_CSI_DRIVER = "v1.10.0-eksbuild.1"
EKS_ADDON_VPC_CNI = "v1.23.0-eksbuild.1"
EKS_ADDON_COREDNS = "v1.14.0-eksbuild.1"
EKS_ADDON_KUBE_PROXY_BY_MINOR: Mapping[str, str] = MappingProxyType(
    {
        "1.36": "v1.36.0-eksbuild.1",
        "1.37": "v1.37.0-eksbuild.1",
    }
)
AURORA_POSTGRES_VERSION = "17.10"
VALKEY_MAJOR_ENGINE_VERSION = "9"
EMR_SERVERLESS_RELEASE_LABEL = "emr-7.14.0"
LAMBDA_PYTHON_RUNTIME = "PYTHON_3_14"
LAMBDA_NODEJS_RUNTIME = "NODEJS_24_X"
PY
    printf '# the stack reads its pins from constants.py\n' > "$root/gco/stacks/regional_stack.py"
    printf 'AWS_CLI_IMAGE = "public.ecr.aws/aws-cli/aws-cli:2.36.41@sha256:%s"\n' "$DIGEST_A" > "$root/gco/services/inference_monitor_deployments.py"
    # The TLS sidecar's image, split across two literals as the real constant
    # is; the Slurm smoke Job below carries its Docker Hub copy.
    printf 'ENDPOINT_TLS_PROXY_IMAGE = (\n    "public.ecr.aws/docker/library/python:3.14.9-slim@"\n    "sha256:%s"\n)\n' "$DIGEST_A" > "$root/gco/services/inference_monitor_tls.py"
    printf 'SLURM_IMAGE_TAG = "26.05.5-ubuntu24.04"\nSLURM_API_VERSION = "v0.0.45"\n' > "$root/gco/slurm_config.py"
    # The AWS PCS pins the scan reads without importing: the lifecycle
    # scripts beside CDK code, the annotated tuple and nested default, and
    # the lookup Lambda's name patterns.
    cat > "$root/gco/stacks/pcs_cluster.py" <<'PY'
from aws_cdk import Stack  # not importable here: the scan must read, not import
PCS_LIFECYCLE_SCRIPTS_PREFIX = "aws-pcs-node-lifecycle-scripts"
PCS_MOUNT_EFS_SCRIPT = "mount-efs-v1.0.0.sh"
PCS_MOUNT_FSX_SCRIPT = "mount-fsx-lustre-v1.0.0.sh"
PCS_CLOUDWATCH_LOGS_SCRIPT = "configure-cloudwatch-logs-v1.0.0.sh"
PY
    cat > "$root/gco/pcs_config.py" <<'PY'
from typing import Any
PCS_SUPPORTED_SLURM_VERSIONS: tuple[str, ...] = ("25.11", "26.05")
PCS_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "managed": {
        "cluster_name": None,
        "slurm_version": "25.11",
        "size": "SMALL",
    },
}
PY
    cat > "$root/lambda/pcs-lookup/handler.py" <<'PY'
import boto3  # not importable here either
SAMPLE_NAME_PATTERN = "aws-pcs-sample_ami-al2023-{architecture}*"
DLAMI_NAME_PATTERN = "aws-pcs-ready-dlami-base-ubuntu2404-{architecture}-*"
DLAMI_SSM_PARAMETER = "/aws/service/pcs/ami/dlami-base-ubuntu2404/{architecture}/latest/ami-id"
PY
    # The default serving images, which the scan reads from their pin file
    # rather than from the examples' copies.
    cat > "$root/gco/stacks/default_images.json" <<'JSON'
{"images": {
  "vllm": {"repository": "vllm/vllm-openai", "tag": "v0.28.0", "description": "d"},
  "sglang": {"repository": "lmsysorg/sglang", "tag": "v0.5.21", "description": "d"},
  "triton": {"repository": "nvcr.io/nvidia/tritonserver", "tag": "26.01-py3", "description": "d"}
}}
JSON
    # The HyperPod health-monitoring agent copy: the two DaemonSets with the
    # capacity-provider expression first (an inline list the scan must step
    # over) and short instance-type lists, plus the tag and Region pins.
    cat > "$root/lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml" <<'YAML'
# kics-scan disable=5308a7a8-06f8-45ac-bf10-791fe21de46e
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent
  namespace: aws-hyperpod
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: gco.aws/capacity-provider
                    operator: In
                    values: ["hyperpod"]
                  - key: node.kubernetes.io/instance-type
                    operator: In
                    values:
                      - ml.p5.48xlarge
                      - ml.g5.xlarge
      containers:
        - name: health-monitoring-agent
          image: "{{HYPERPOD_HMA_IMAGE}}"
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent-non-nvidia
  namespace: aws-hyperpod
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: gco.aws/capacity-provider
                    operator: In
                    values: ["hyperpod"]
                  - key: node.kubernetes.io/instance-type
                    operator: In
                    values:
                      - ml.trn1.32xlarge
                      - ml.inf2.xlarge
      containers:
        - name: health-monitoring-agent-non-nvidia
          image: "{{HYPERPOD_HMA_IMAGE}}"
YAML
    cat > "$root/gco/hyperpod_config.py" <<'PY'
from collections.abc import Mapping
from gco.config import load  # not importable here: the scan must read, not import
HEALTH_MONITORING_AGENT_TAG = "1.0.2710.0_1.0.501.0"
HEALTH_MONITORING_AGENT_ACCOUNTS: Mapping[str, str] = {
    "us-east-1": "111122223333",
    "eu-west-1": "444455556666",
}
PY
    # HyperPod's CreateCluster accepts cdk.json's minor here, so the AMI tree
    # alone decides the minor a HyperPod Region runs.
    cat > "$root/cli/hyperpod_preflight.py" <<'PY'
import boto3  # not importable here: the scan must read, not import
HYPERPOD_CREATE_CLUSTER_NEWEST_K8S = "1.37"
PY
    mkdir -p "$root/cli/dashboard"
    cat > "$root/cli/dashboard/regions.py" <<'PY'
"""Where AWS Regions are, for drawing them on the dashboard's map."""

REGION_COORDINATES: dict[str, tuple[float, float]] = {
    "eu-west-1": (53.35, -6.26),
    "us-east-1": (39.04, -77.49),
    "us-west-2": (45.84, -119.70),
}
PY
    cat > "$root/cli/autopilot.py" <<'PY'
CLAUDE_CODE_VERSION = "2.1.252"
CODEX_VERSION = "0.152.0"
OPENCODE_VERSION = "1.18.31"
COMPANION_MCP_SERVERS = (
    CompanionServer(name="aws-docs", registry="pypi", package="awslabs.aws-documentation-mcp-server", command="uvx"),
    CompanionServer(name="memory", registry="npm", package="@modelcontextprotocol/server-memory", command="npx"),
    CompanionServer(name="wiki", url="https://mcp.example.test/mcp"),
)
PY
    cat > "$root/Dockerfile.cli" <<EOF
FROM python:3.14.7-slim
ARG APT_SECURITY_EPOCH=${today}
ARG NODE_VERSION=v24.21.0
ARG NPM_VERSION=12.0.2
ARG CDK_VERSION=2.1140.0
ARG KUBECTL_VERSION=v1.37.1
ARG AWSCLI_VERSION=2.36.41
ARG DOCKER_VERSION=29.8.0
ARG BUILDX_VERSION=v0.37.0
ARG UV_VERSION=0.12.11
ARG SESSION_MANAGER_PLUGIN_VERSION=1.2.896.0
EOF
    cat > "$root/lambda/helm-installer/Dockerfile" <<EOF
FROM public.ecr.aws/lambda/python:3.14
ARG DNF_SECURITY_EPOCH=${today}
RUN curl -fsSL https://get.helm.sh/helm-v4.2.4-linux-amd64.tar.gz -o /tmp/helm.tar.gz \\
    && echo "${DIGEST_A}  /tmp/helm.tar.gz" | sha256sum -c - \\
    && curl -fsSL https://dl.k8s.io/release/v1.37.1/bin/linux/amd64/kubectl -o /tmp/kubectl \\
    && echo "${DIGEST_B}  /tmp/kubectl" | sha256sum -c -
EOF
    cat > "$root/lambda/helm-installer/charts.yaml" <<'YAML'
charts:
  keda:
    repo_url: https://kedacore.github.io/charts
    chart: keda
    version: 2.20.2
    values:
      image:
        registry: ghcr.io
        repository: kedacore/keda
        tag: 2.20.2
  kueue:
    repo_url: oci://registry.k8s.io/kueue/charts
    chart: kueue
    version: 0.19.2
    use_oci: true
  slinky-slurm:
    repo_url: oci://ghcr.io/slinkyproject/charts
    chart: slurm
    version: 1.2.3
    use_oci: true
    values:
      nodesetDefaults:
        slurmd:
          image:
            repository: ghcr.io/slinkyproject/slurmd
            tag: "26.05.5-ubuntu24.04"
YAML
    printf 'kind: Pod\nspec:\n  containers:\n    - image: busybox:1.38.0\n    - image: gco/api:1.0.0\n' > "$root/lambda/kubectl-applier-simple/manifests/10-probe.yaml"
    printf 'kind: Function\nspec:\n  package:\n    xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5@sha256:%s\n' "$DIGEST_B" > "$root/lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml"
    printf 'kind: Job\nspec:\n  containers:\n    - image: rayproject/ray:2.58.0\n    - image: busybox:latest\n' > "$root/examples/ray-job.yaml"
    printf 'kind: Pod\nspec:\n  containers:\n    - image: public.ecr.aws/docker/library/busybox:1.38.0@sha256:%s\n' "$DIGEST_B" > "$root/scripts/live_release_validation/manifests/smoke.yaml"
    printf 'kind: Job\nspec:\n  containers:\n    - image: docker.io/library/python:3.14.9-slim@sha256:%s\n' "$DIGEST_A" > "$root/scripts/live_release_validation/manifests/slurm-smoke.yaml"
    cat > "$root/.pre-commit-config.yaml" <<'YAML'
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.16.5
    hooks:
      - id: ruff
  - repo: https://github.com/DavidAnson/markdownlint-cli2
    rev: v0.23.2
    hooks:
      - id: markdownlint-cli2
YAML
    printf '3.14\n' > "$root/.python-version"
    printf '4.0.1\n' > "$root/.ruby-version"
    printf 'v24.21.0\n' > "$root/.nvmrc"
    printf 'FROM python:3.14.7-slim\nARG APT_SECURITY_EPOCH=%s\n' "$today" > "$root/service_images/Dockerfile.service"
}

# run_scan <root> [VAR=value ...] — the driver from <root>, faked PATH, the
# two GitHub files captured under $BATS_TEST_TMPDIR.
run_scan() {
    local root="$1"
    shift
    GITHUB_OUTPUT="$BATS_TEST_TMPDIR/github-output"
    GITHUB_STEP_SUMMARY="$BATS_TEST_TMPDIR/github-step-summary"
    : > "$GITHUB_OUTPUT"
    : > "$GITHUB_STEP_SUMMARY"
    run env -u GITHUB_TOKEN -u GH_TOKEN PATH="$FAKE_BIN:$PATH" TMPDIR="$BATS_TEST_TMPDIR" \
        GITHUB_OUTPUT="$GITHUB_OUTPUT" GITHUB_STEP_SUMMARY="$GITHUB_STEP_SUMMARY" \
        FAKE_AWS_CDK=present DEPS_SCAN_RETRY_DELAY_SECONDS=0 "$@" \
        bash -c 'cd "$1" && exec bash "$2"' _ "$root" "$SCRIPT"
}

report_path() {
    sed -n 's/^report_path=//p' "$GITHUB_OUTPUT"
}
findings_path() {
    sed -n 's/^findings_path=//p' "$GITHUB_OUTPUT"
}

@test "dependency-scan.sh passes bash -n and shellcheck" {
    bash -n "$SCRIPT"
    command -v shellcheck &>/dev/null || skip "shellcheck not installed"
    shellcheck -x "$SCRIPT"
}

@test "a checkout whose pins are all current and consistent scans clean and complete" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root"

    [ "$status" -eq 0 ]
    [[ "$output" == *"All Python dependencies are up to date."* ]]
    [[ "$output" == *"All npm direct dependencies are up to date."* ]]
    [[ "$output" == *"every runner label in use is the newest generally-available image."* ]]
    [[ "$output" == *"ubuntu-latest pins ubuntu-24.04; ubuntu-26.04 exists but is still in preview."* ]]
    [[ "$output" == *".ruby-version pins 4.0.1; newest supported series is 4.0."* ]]
    [[ "$output" == *"Slurm images are on ubuntu24.04; newest adoptable Ubuntu LTS is 24.04."* ]]
    [[ "$output" == *"Offline NodePool/watch-list policy is current."* ]]
    [[ "$output" == *"Live EC2 accelerator catalog is current."* ]]
    [[ "$output" == *"Incomplete lookups:       0"* ]]
    [[ "$output" == *"All dependencies are up to date."* ]]
    [[ "$output" != *"INCOMPLETE:"* ]]
    grep -qx 'has_drift=false' "$GITHUB_OUTPUT"
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    [ "$(grep -c 'report_path=' "$GITHUB_OUTPUT")" = "0" ]
    grep -q '^All dependencies are up to date.$' "$GITHUB_STEP_SUMMARY"
    [ "$(grep -c 'Incomplete or skipped' "$GITHUB_STEP_SUMMARY")" = "0" ]
    # The findings document is written even with nothing to report, so a
    # consumer can say so from the same source.
    local findings
    findings="$(findings_path)"
    [ -f "$findings" ]
    [[ "$output" == *"Wrote findings to ${findings}"* ]]
    [ "$(jq -r '.schema' "$findings")" = "gco.dependency-scan.findings/1" ]
    [ "$(jq -r '.has_drift' "$findings")" = "false" ]
    [ "$(jq -r '.scan_complete' "$findings")" = "true" ]
    [ "$(jq -r '.surfaces | length' "$findings")" = "29" ]
    [ "$(jq -r '[.surfaces[].count] | add' "$findings")" = "0" ]
    [ "$(jq -r '[.surfaces[] | select(.skipped != null)] | length' "$findings")" = "0" ]
    # Every surface was consulted through the faked tools.
    grep -q '^pip install -e .\[dev\]' "$CALLS"
    grep -q '^curl https://registry.npmjs.org/aws-cdk/latest' "$CALLS"
    grep -q '^curl https://registry.npmjs.org/@anthropic-ai%2Fclaude-code/latest' "$CALLS"
    grep -q '^curl https://pypi.org/pypi/setuptools/json' "$CALLS"
    grep -q '^curl https://dl.k8s.io/release/stable-1.37.txt' "$CALLS"
    grep -q '^skopeo list-tags --retry-times 3 docker://docker.io/library/busybox' "$CALLS"
    grep -q '^skopeo inspect --retry-times 3 --raw docker://public.ecr.aws/aws-cli/aws-cli:2.36.41' "$CALLS"
    # The TLS sidecar's digest is bound to its tag on the registry its pods
    # pull from, Amazon ECR Public's mirror, and that tag joins the sweep
    # beside the Docker Hub tag of the smoke Job's copy.
    grep -q '^skopeo inspect --retry-times 3 --raw docker://public.ecr.aws/docker/library/python:3.14.9-slim$' "$CALLS"
    grep -q '^skopeo list-tags --retry-times 3 docker://public.ecr.aws/docker/library/python$' "$CALLS"
    grep -q '^skopeo list-tags --retry-times 3 docker://docker.io/library/python$' "$CALLS"
    # The Crossplane Function package's digest is bound to its tag, but the
    # package stays out of the image sweep: its release drift is the GitHub
    # release check's, and the sweep would report the same release twice.
    grep -q '^skopeo inspect --retry-times 3 --raw docker://xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5' "$CALLS"
    [ "$(grep -c '^skopeo list-tags .*function-go-templating' "$CALLS")" = "0" ]
    # The kind node image likewise: its digest is bound to its tag, the tag's
    # patch drift is the CI tooling check's own list-tags call, and it stays
    # out of the generic image sweep (which would list the tag a second time).
    grep -q '^skopeo inspect --retry-times 3 --raw docker://kindest/node:v1.37.0' "$CALLS"
    # A digest-pinned workflow image: its digest is bound to its tag, and its
    # tag rides the sweep (the free-form workflow scan never matched
    # <namespace>/<repo>:<tag> names).
    grep -q '^skopeo inspect --retry-times 3 --raw docker://hadolint/hadolint:v2.14.0-debian' "$CALLS"
    # The CRD catalog commit the manifest validator reads is compared with
    # the catalog's main head.
    grep -q '^curl https://api.github.com/repos/datreeio/CRDs-catalog/commits/main' "$CALLS"
    grep -q '^skopeo list-tags --retry-times 3 docker://docker.io/hadolint/hadolint' "$CALLS"
    [ "$(grep -c '^skopeo list-tags --retry-times 3 docker://docker.io/kindest/node' "$CALLS")" = "1" ]
    grep -q '^helm repo add keda https://kedacore.github.io/charts --force-update' "$CALLS"
    grep -q '^helm show chart oci://registry.k8s.io/kueue/charts/kueue' "$CALLS"
    grep -q '^aws eks describe-addon-versions --addon-name metrics-server --kubernetes-version 1.37' "$CALLS"
    # kube-proxy is pinned per minor: the cdk.json minor's build goes through
    # the add-on check, every other pinned minor through the EKS version check
    # (one lookup each, none for the cdk.json minor twice), and the HyperPod
    # node AMI tree names the minor a HyperPod Region runs.
    grep -q '^aws eks describe-addon-versions --addon-name kube-proxy --kubernetes-version 1.37' "$CALLS"
    grep -q '^aws eks describe-addon-versions --addon-name kube-proxy --kubernetes-version 1.36' "$CALLS"
    [ "$(grep -c '^aws eks describe-addon-versions --addon-name kube-proxy' "$CALLS")" = "2" ]
    grep -q '^aws ssm get-parameters-by-path --path /aws/service/sagemaker-hyperpod/ami/x86_64 --recursive --region us-east-1' "$CALLS"
    grep -q '^aws ssm get-parameters-by-path --path /aws/service/global-infrastructure/regions --region us-east-1' "$CALLS"
    [[ "$output" == *"Dashboard Region coords:  0"* ]]
    grep -q '^aws bedrock list-foundation-models --by-output-modality EMBEDDING' "$CALLS"
    grep -q '^curl https://docs.aws.amazon.com/pcs/latest/userguide/slurm-versions.html$' "$CALLS"
    grep -q '^aws s3api list-objects-v2 --bucket aws-pcs-repo-us-east-1 --prefix aws-pcs-node-lifecycle-scripts/ --region us-east-1' "$CALLS"
    grep -q '^aws ssm get-parameters-by-path --path /aws/service/pcs/ami --recursive --region us-east-1' "$CALLS"
    grep -q '^aws ec2 describe-images --owners amazon --region us-east-1 --filters Name=name,Values=aws-pcs-sample_ami-\*' "$CALLS"
    [[ "$output" == *"PCS Slurm versions:       0"* ]]
    [[ "$output" == *"Run:ai API contract:      0"* ]]
    [[ "$output" == *"every published version from the contract's minimum serves what the reader uses."* ]]
    [[ "$output" == *"PCS scripts and AMIs:     0"* ]]
    [[ "$output" == *"HyperPod health agent:    0"* ]]
    grep -q '^curl https://raw.githubusercontent.com/aws/sagemaker-hyperpod-cli/main/helm_chart/HyperPodHelmChart/charts/health-monitoring-agent/templates/health-monitoring-agent.yaml$' "$CALLS"
    grep -q '^curl https://raw.githubusercontent.com/aws/sagemaker-hyperpod-cli/main/helm_chart/HyperPodHelmChart/charts/health-monitoring-agent/templates/_helpers.tpl$' "$CALLS"
    grep -q '^curl https://raw.githubusercontent.com/aws/sagemaker-hyperpod-cli/main/helm_chart/readme.md$' "$CALLS"
}

@test "one release newer on every surface produces a complete drift report with every section" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root" FAKE_DRIFT=1 FAKE_RUNNER_IMAGES=drift FAKE_ACCELERATOR=drift FAKE_RUNAI_API=drift

    [ "$status" -eq 0 ]
    [[ "$output" == *"Found 3 outdated Python package(s)"* ]]
    [[ "$output" == *"  - boto3: 1.40.0 -> 2.40.0"* ]]
    [[ "$output" == *"  - setuptools: 84.0.0 -> 85.0.0"* ]]
    [[ "$output" == *"  - AWSCLI_VERSION: 2.36.41 -> 2.36.42"* ]]
    [[ "$output" == *"  - .: aws-cdk 2.1140.0 -> 3.1140.0"* ]]
    [[ "$output" == *"  - busybox:1.38.0 -> 2.38.0"* ]]
    # The serving defaults drift from gco/stacks/default_images.json alone.
    [[ "$output" == *"  - vllm/vllm-openai:v0.28.0 -> v1.28.0"* ]]
    [[ "$output" == *"  - lmsysorg/sglang:v0.5.21 -> v1.5.21"* ]]
    [[ "$output" == *"  - nvcr.io/nvidia/tritonserver:26.01-py3 -> 27.01-py3"* ]]
    [[ "$output" == *"  - public.ecr.aws/aws-cli/aws-cli:2.36.41: committed digest does not match the tag"* ]]
    [[ "$output" == *"  - public.ecr.aws/docker/library/python:3.14.9-slim: committed digest does not match the tag (gco/services/inference_monitor_tls.py)"* ]]
    [[ "$output" == *"  - public.ecr.aws/docker/library/python:3.14.9-slim -> 4.14.9-slim"* ]]
    [[ "$output" == *"  - xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5: committed digest does not match the tag (lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml)"* ]]
    [[ "$output" == *"  - kindest/node:v1.37.0: committed digest does not match the tag (.github/workflows/integration-tests.yml KIND_NODE_IMAGE)"* ]]
    [[ "$output" == *"  - hadolint/hadolint:v2.14.0-debian: committed digest does not match the tag (.github/workflows)"* ]]
    # ...and its tag is compared like any other image's.
    [[ "$output" == *"  - hadolint/hadolint:v2.14.0-debian -> v3.14.0-debian"* ]]
    [[ "$output" == *"  - datreeio/CRDs-catalog (CRD_CATALOG_COMMIT): 0123456789ab -> 123456789abc"* ]]
    [[ "$output" == *"  - pip-audit (PIP_AUDIT_VERSION): 2.10.1 -> v3.10.1"* ]]
    [[ "$output" == *"  - cfn-lint (CFN_LINT_VERSION): 1.61.0 -> v2.61.0"* ]]
    [[ "$output" == *"  - keda (keda): 2.20.2 -> 3.20.2"* ]]
    [[ "$output" == *"  - kueue (kueue): 0.19.2 -> 1.19.2"* ]]
    [[ "$output" == *"  - metrics-server: v0.9.0-eksbuild.7 -> v1.9.0-eksbuild.7"* ]]
    [[ "$output" == *"  - vpc-cni: v1.23.0-eksbuild.1 -> v2.23.0-eksbuild.1"* ]]
    [[ "$output" == *"  - coredns: v1.14.0-eksbuild.1 -> v2.14.0-eksbuild.1"* ]]
    [[ "$output" == *"  - kube-proxy: v1.37.0-eksbuild.1 -> v2.37.0-eksbuild.1"* ]]
    [[ "$output" == *"  - kubernetes_version: 1.37 -> 2.37 (std support ends 2027-01-15)"* ]]
    # The other pinned minor's kube-proxy build is the EKS version section's
    # row, with that minor's own standard-support end. The HyperPod AMI tree
    # reaching past cdk.json's minor asks nothing of the pins.
    [[ "$output" == *"  - kube-proxy@1.36: v1.36.0-eksbuild.1 -> v2.36.0-eksbuild.1"* ]]
    [[ "$output" != *"kube-proxy@2.37"* ]]
    [[ "$output" != *"HyperPod node AMIs stop at"* ]]
    # ...but its CreateCluster pin does: the newer AMI is the cue to try the
    # newer minor in a release run.
    [[ "$output" == *"  - HyperPod CreateCluster pin vs node AMIs: HyperPod node AMIs reach 2.37, HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is 1.37"* ]]
    [[ "$output" == *"  - aurora-postgresql: 17.10 -> 18.10"* ]]
    [[ "$output" == *"  - valkey: 9 -> 10"* ]]
    [[ "$output" == *"  - emr-serverless: emr-7.14.0 -> emr-7.14.1"* ]]
    [[ "$output" == *"  - bedrock mission_default_model_id: global.anthropic.claude-opus-5 -> global.anthropic.claude-opus-6"* ]]
    # The Kimi generation marker (k3 -> k4) folds into one model family, so the
    # OpenCode default is flagged just like the Claude and Codex defaults.
    [[ "$output" == *"  - bedrock codex_default_model_id: global.openai.gpt-5.6-sol -> global.openai.gpt-6.6-sol"* ]]
    [[ "$output" == *"  - bedrock opencode_default_model_id: global.moonshotai.kimi-k3 -> global.moonshotai.kimi-k4"* ]]
    [[ "$output" == *"  - vector_store embedding_model_id: amazon.titan-embed-text-v2:0 -> amazon.titan-embed-text-v3:0"* ]]
    # PCS: a Slurm version the guide supports that the tuple lacks (the
    # fixture's newest, 26.05, bumped), a patch-newer lifecycle script per
    # pin, and a newer release of each AMI family's OS line.
    [[ "$output" == *"  - PCS_SUPPORTED_SLURM_VERSIONS: 27.05 is supported upstream (EOL 2999-12-31) but not listed"* ]]
    [[ "$output" == *"  - PCS_MOUNT_EFS_SCRIPT: mount-efs-v1.0.0.sh -> mount-efs-v1.0.1.sh"* ]]
    [[ "$output" == *"  - PCS_MOUNT_FSX_SCRIPT: mount-fsx-lustre-v1.0.0.sh -> mount-fsx-lustre-v1.0.1.sh"* ]]
    [[ "$output" == *"  - PCS_CLOUDWATCH_LOGS_SCRIPT: configure-cloudwatch-logs-v1.0.0.sh -> configure-cloudwatch-logs-v1.0.1.sh"* ]]
    [[ "$output" == *"  - DLAMI_SSM_PARAMETER: dlami-base-ubuntu2404 -> dlami-base-ubuntu2405 (newer PCS-ready DLAMI base)"* ]]
    [[ "$output" == *"  - SAMPLE_NAME_PATTERN: al2023 -> al2024 (newer sample AMI base)"* ]]
    [[ "$output" == *"PCS Slurm versions:       1"* ]]
    [[ "$output" == *"PCS scripts and AMIs:     5"* ]]
    # The newest LTS major and the pinned major's own newest release.
    [[ "$output" == *"  - NODE_VERSION: v24.21.0 -> v25.21.0 (newest in its line: v24.21.1)"* ]]
    grep -qF -- '| `NODE_VERSION` | v24.21.0 | v25.21.0 | v24.21.1 |' "$(report_path)"
    grep -qF -- '| `UV_VERSION` | 0.12.11 | 1.12.11 | — |' "$(report_path)"
    [[ "$output" == *"  - UV_VERSION: 0.12.11 -> 1.12.11"* ]]
    # The smoke Job's Docker Hub python and the TLS sidecar's ECR Public copy
    # are looked up in their own registries and reported as one image, with
    # the newest tag in the pin's own 3.14 line beside the newest overall.
    [[ "$output" == *"  - docker.io/library/python:3.14.9-slim -> 4.14.9-slim (newest in its line: 3.14.10-slim)"* ]]
    grep -qF -- "| docker.io/library/python, public.ecr.aws/docker/library/python | 3.14.9-slim | 4.14.9-slim | 3.14.10-slim |" "$(report_path)"
    [ "$(grep -cF -- "| public.ecr.aws/docker/library/python | 3.14.9-slim | 4.14.9-slim |" "$(report_path)")" = "0" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "Docker Images") | .findings[] | select(.current == "3.14.9-slim") | "\(.image) \(.latest) \(.latest_in_line) \(.spellings | join(","))"' "$(findings_path)")" = "docker.io/library/python 4.14.9-slim 3.14.10-slim docker.io/library/python,public.ecr.aws/docker/library/python" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "Dockerfile.cli Pins") | .findings[] | select(.pin == "NODE_VERSION") | .latest_in_line' "$(findings_path)")" = "v24.21.1" ]
    [[ "$output" == *"  - SESSION_MANAGER_PLUGIN_VERSION: 1.2.896.0 -> 2.2.896.0"* ]]
    [[ "$output" == *"  - CLAUDE_CODE_VERSION: 2.1.252 -> 3.1.252"* ]]
    [[ "$output" == *"  - CODEX_VERSION: 0.152.0 -> 1.152.0"* ]]
    [[ "$output" == *"  - OPENCODE_VERSION: 1.18.31 -> 2.18.31"* ]]
    [[ "$output" == *"  - https://github.com/astral-sh/ruff-pre-commit: v0.16.5 -> v1.16.5"* ]]
    [[ "$output" == *"  - LAMBDA_PYTHON_RUNTIME: PYTHON_3_14 -> PYTHON_4_14"* ]]
    [[ "$output" == *"  - LAMBDA_NODEJS_RUNTIME: NODEJS_24_X -> NODEJS_25_X"* ]]
    [[ "$output" == *"  - python (LAMBDA_PYTHON_RUNTIME): 3.14 -> 4.14"* ]]
    [[ "$output" == *"  - ruby (.ruby-version): 4.0.1 -> 5.0"* ]]
    # The Slurm patch on the same base is the image sweep's row; the base
    # move is the Ubuntu LTS section's, and only because the registry
    # publishes the pinned Slurm version on the newer base.
    [[ "$output" == *"  - ghcr.io/slinkyproject/slurmd:26.05.5-ubuntu24.04 -> 27.05.5-ubuntu24.04"* ]]
    [[ "$output" == *"  - SLURM_IMAGE_TAG (gco/slurm_config.py): 26.05.5-ubuntu24.04 -> 26.05.5-ubuntu25.04 (Ubuntu 25.04 LTS)"* ]]
    [[ "$output" == *"  - runner ubuntu-latest: ubuntu-22.04 -> ubuntu-24.04"* ]]
    [[ "$output" == *"  - Trivy (install-trivy action default): v0.74.0 -> v1.74.0"* ]]
    [[ "$output" == *"  - Crossplane function-go-templating (post-helm-crossplane.yaml): v0.12.5 -> v1.12.5"* ]]
    [[ "$output" == *"  - kubectl (helm-installer Dockerfile): v1.37.1 -> v2.37.1"* ]]
    [[ "$output" == *"  - kind node image (kindest/node): v1.37.0 -> v1.37.1"* ]]
    [[ "$output" == *"Found 2 offline accelerator policy finding(s)."* ]]
    [[ "$output" == *"Found 2 live EC2 catalog drift finding(s)."* ]]
    # The HyperPod agent copy: a type one generation newer at the head of each
    # list, a newer default tag, and a Region the readme now publishes to.
    [[ "$output" == *"  - health-monitoring-agent instance types: 2 -> 3 (add ml.p6.48xlarge)"* ]]
    [[ "$output" == *"  - health-monitoring-agent-non-nvidia instance types: 2 -> 3 (add ml.trn2.32xlarge)"* ]]
    [[ "$output" == *"  - HEALTH_MONITORING_AGENT_TAG: 1.0.2710.0_1.0.501.0 -> 2.0.2710.0_1.0.501.0"* ]]
    [[ "$output" == *"  - HEALTH_MONITORING_AGENT_ACCOUNTS: 2 -> 3 Regions (add eu-south-2)"* ]]
    [[ "$output" == *"HyperPod health agent:    4"* ]]
    [[ "$output" == *"Incomplete lookups:       0"* ]]
    grep -qx 'has_drift=true' "$GITHUB_OUTPUT"
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    local report
    report="$(report_path)"
    [ -f "$report" ]
    local section
    for section in "## Summary" "## Python Packages" "## npm Packages" "## Docker Images" "## Helm Charts" \
            "## EKS Add-ons" "## EKS Kubernetes Version" "## Aurora PostgreSQL Engine" \
            "## ElastiCache Valkey Engine" "## Dashboard Region Coordinates" "## EMR Serverless" \
            "## Bedrock Default Model" "## PCS Slurm Versions" "## PCS Lifecycle Scripts and AMIs" \
            "## HyperPod Health Monitoring Agent" "## Accelerator Catalog and NodePools" "## Dockerfile.cli Pins" \
            "## GCO Autopilot Pins" "## Pre-commit Hooks" "## CDK Enum Constants" "## Python Release" \
            "## Runner Images" "## NVIDIA Run:ai API" "## Ruby Release" "## Ubuntu LTS Base" "## CI Tooling" \
            "## Action Required"; do
        grep -qF -- "$section" "$report" || { echo "missing section: $section"; false; }
    done
    grep -qF -- "| [Python Packages](#python-packages) | 3 update(s) | routine |" "$report"
    grep -qF -- "| [Ubuntu LTS Base](#ubuntu-lts-base) | 1 update(s) | informational |" "$report"
    grep -qF -- "| [ElastiCache Valkey Engine](#elasticache-valkey-engine) | 1 update(s) | routine |" "$report"
    grep -qF -- "| valkey | 9 | 10 |" "$report"
    grep -qF -- "| [Dashboard Region Coordinates](#dashboard-region-coordinates) | 1 update(s) | routine |" "$report"
    grep -qF -- "| ap-southeast-7 | Asia Pacific (Thailand) (TH, TH-10) | missing from REGION_COORDINATES | add the metro's (latitude, longitude) to REGION_COORDINATES in cli/dashboard/regions.py |" "$report"
    [[ "$output" == *"  - ap-southeast-7: public Region without coordinates on the dashboard map — Asia Pacific (Thailand) (TH, TH-10)"* ]]
    grep -qF -- "| [HyperPod Health Monitoring Agent](#hyperpod-health-monitoring-agent) | 4 update(s) | routine |" "$report"
    grep -qF -- "| health-monitoring-agent nodeAffinity (51-hyperpod-health-monitoring-agent.yaml) | 2 instance types | 3 instance types | add ml.p6.48xlarge |" "$report"
    grep -qF -- "| HEALTH_MONITORING_AGENT_TAG (gco/hyperpod_config.py) | 1.0.2710.0_1.0.501.0 | 2.0.2710.0_1.0.501.0 | bump the tag |" "$report"
    grep -qF -- "| HEALTH_MONITORING_AGENT_ACCOUNTS (gco/hyperpod_config.py) | 2 Regions | 3 Regions | add eu-south-2 |" "$report"
    grep -qF -- "re-run the live release" "$report"
    grep -qF -- "| SLURM_IMAGE_TAG (gco/slurm_config.py) | 26.05.5-ubuntu24.04 | 26.05.5-ubuntu25.04 |" "$report"
    grep -qF -- "| [PCS Slurm Versions](#pcs-slurm-versions) | 1 update(s) | act soon |" "$report"
    grep -qF -- "| 2.27 | GET /api/v1/nodes | response field nodes[].gpuInfo.gpuType missing | update cli/capacity/runai.py and gco/config/runai_api_contract.json |" "$report"
    grep -qF -- "| [NVIDIA Run:ai API](#nvidia-runai-api) | 1 update(s) | act soon |" "$report"
    # The OpenAPI version in the add row is the tree's SLURM_API_VERSION.
    grep -qF -- "| PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py) | 25.11, 26.05 | 27.05 supported (EOL 2999-12-31) | add it once a cluster on it is confirmed to serve slurmrestd OpenAPI v0.0.45 |" "$report"
    # The runtime enum rows say the series moves with its copies, and with
    # the new series' enum already offered the Python Release section stops
    # saying to wait for it (the 2026-11-30 report still did).
    grep -qF -- "lint:pins:consistency\` fails a pull request that moves" "$report"
    grep -qF -- "already exposes \`Runtime.PYTHON_4_14\`" "$report"
    ! grep -qF -- "wait for the" "$report"
    grep -qF -- "| PCS_MOUNT_EFS_SCRIPT (gco/stacks/pcs_cluster.py) | mount-efs-v1.0.0.sh | mount-efs-v1.0.1.sh |" "$report"
    grep -qF -- "| DLAMI_SSM_PARAMETER (lambda/pcs-lookup/handler.py) | dlami-base-ubuntu2404 | dlami-base-ubuntu2405 (newer PCS-ready DLAMI base) |" "$report"
    grep -qF -- "| \`.\` | aws-cdk | 2.1140.0 | 3.1140.0 | [npm](https://www.npmjs.com/package/aws-cdk) |" "$report"
    grep -qF -- "#### Retire p2 from the GPU pool" "$report"
    [ "$(grep -c "Skipped checks" "$report")" = "0" ]
    [[ "$output" == *"Wrote report to ${report}"* ]]
    # The report is mirrored into the job summary.
    grep -q '^# Dependency Update Report' "$GITHUB_STEP_SUMMARY"
    # The same findings as a document: one record per summary-table surface,
    # in order, with the rows keyed by column, embedded in the report between
    # the markers a consumer lifts them out with.
    local findings
    findings="$(findings_path)"
    [ -f "$findings" ]
    [[ "$output" == *"Wrote findings to ${findings}"* ]]
    [ "$(jq -r '.has_drift' "$findings")" = "true" ]
    [ "$(jq -r '.scan_complete' "$findings")" = "true" ]
    [ "$(jq -c '.incomplete_reasons' "$findings")" = "[]" ]
    [ "$(jq -r '.surfaces[0].surface' "$findings")" = "Python Packages" ]
    [ "$(jq -r '.surfaces[-1].surface' "$findings")" = "Lockfile Freshness" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "Python Packages") | .count' "$findings")" = "3" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "Python Packages") | .findings[0] | keys | join(",")' "$findings")" = "current,latest,name" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "npm Packages") | .findings[] | select(.package == "aws-cdk") | "\(.graph) \(.current) \(.latest)"' "$findings")" = ". 2.1140.0 3.1140.0" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "EMR Serverless") | .findings[0] | "\(.release) \(.current) \(.latest)"' "$findings")" = "emr-serverless emr-7.14.0 emr-7.14.1" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "EKS Kubernetes Version") | .findings[0].standard_support_ends' "$findings")" = "2027-01-15" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "EKS Kubernetes Version") | .findings[1] | "\(.pin) \(.current) \(.latest) \(.standard_support_ends)"' "$findings")" = "kube-proxy@1.36 v1.36.0-eksbuild.1 v2.36.0-eksbuild.1 2026-09-15" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "EKS Kubernetes Version") | .count' "$findings")" = "2" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "PCS Slurm Versions") | .urgency + " " + (.count | tostring) + " " + (.findings[0] | keys | join(","))' "$findings")" = "act soon 1 action,current,pin,upstream" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "PCS Lifecycle Scripts and AMIs") | .findings[] | select(.pin | startswith("SAMPLE_NAME_PATTERN")) | .latest' "$findings")" = "al2024 (newer sample AMI base)" ]
    [[ "$(jq -r '.surfaces[] | select(.surface == "Accelerator Catalog and NodePools") | .offline_report_markdown' "$findings")" == *"Retire p2 from the GPU pool"* ]]
    [ "$(jq -r '.surfaces[] | select(.surface == "HyperPod Health Monitoring Agent") | .findings[] | select(.pin | startswith("HEALTH_MONITORING_AGENT_TAG")) | "\(.current) \(.upstream) \(.action)"' "$findings")" = "1.0.2710.0_1.0.501.0 2.0.2710.0_1.0.501.0 bump the tag" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "Accelerator Catalog and NodePools") | .count' "$findings")" = "4" ]
    [ "$(jq -r '[.surfaces[] | select(.count > 0)] | length' "$findings")" -ge 18 ]
    grep -qF -- '<!-- gco-deps-findings:begin -->' "$report"
    grep -qF -- '<!-- gco-deps-findings:end -->' "$report"
    grep -qF -- 'gco deps scan -o json' "$report"
    # What is embedded is the document itself.
    sed -n '/<!-- gco-deps-findings:begin -->/,/<!-- gco-deps-findings:end -->/p' "$report" \
        | sed '1d;2d;$d' | sed '$d' > "$BATS_TEST_TMPDIR/embedded.json"
    jq -e '.schema == "gco.dependency-scan.findings/1"' "$BATS_TEST_TMPDIR/embedded.json" >/dev/null
    [ "$(jq -c '.surfaces' "$BATS_TEST_TMPDIR/embedded.json")" = "$(jq -c '.surfaces' "$findings")" ]
}

@test "without AWS credentials every credential-dependent section is skipped and the scan is incomplete" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root" FAKE_AWS=none

    [ "$status" -eq 0 ]
    [[ "$output" == *"No AWS credentials available (scan needs eks:DescribeAddonVersions)"* ]]
    [[ "$output" == *"No AWS credentials available (scan needs eks:DescribeClusterVersions)"* ]]
    [[ "$output" == *"No AWS credentials available (scan needs rds:DescribeDBEngineVersions)"* ]]
    [[ "$output" == *"No AWS credentials available (scan needs elasticache:DescribeCacheEngineVersions)"* ]]
    [[ "$output" == *"ElastiCache Valkey:       (skipped)"* ]]
    [[ "$output" == *"Dashboard Region coords:  (skipped)"* ]]
    [[ "$output" == *"No AWS credentials available (scan needs ssm:GetParametersByPath on /aws/service/global-infrastructure/regions)"* ]]
    [[ "$output" == *"No AWS credentials available (scan needs elasticmapreduce:ListReleaseLabels)"* ]]
    [[ "$output" == *"No AWS credentials available (scan needs bedrock:ListInferenceProfiles)"* ]]
    [[ "$output" == *"No AWS credentials available for the online EC2 catalog check"* ]]
    [[ "$output" == *"No AWS credentials available (scan needs s3:ListBucket on aws-pcs-repo-*, ssm:GetParametersByPath and ec2:DescribeImages)"* ]]
    [[ "$output" == *"EKS add-ons outdated:     (skipped)"* ]]
    # The Slurm-version half reads a public page, so it still runs.
    [[ "$output" == *"PCS Slurm versions:       0"* ]]
    [[ "$output" == *"Run:ai API contract:      0"* ]]
    [[ "$output" == *"every published version from the contract's minimum serves what the reader uses."* ]]
    [[ "$output" == *"PCS scripts and AMIs:     (skipped)"* ]]
    [[ "$output" == *"Accelerator catalog:      0 (online skipped)"* ]]
    [[ "$output" == *"No drift was found in completed checks, but the scan is incomplete."* ]]
    grep -qx 'has_drift=false' "$GITHUB_OUTPUT"
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
    grep -q '_Incomplete or skipped checks: EKS add-ons skipped: No AWS credentials' "$GITHUB_STEP_SUMMARY"
    [ "$(grep -c '^aws eks' "$CALLS")" = "0" ]
    [ "$(grep -c '^aws elasticache' "$CALLS")" = "0" ]
    [ "$(grep -c '^aws s3api' "$CALLS")" = "0" ]
    grep -q '^curl https://docs.aws.amazon.com/pcs/latest/userguide/slurm-versions.html$' "$CALLS"
}

@test "the CDK enum check reads the interpreter CDK_ENUM_PYTHON names, not python3" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    # The scan's own python3 has no aws_cdk here and the named interpreter
    # does, so a completed enum check can only have read the latter.
    write_stub "$FAKE_BIN" cdk-latest-python <<'STUB'
#!/usr/bin/env bash
FAKE_AWS_CDK=present exec python3 "$@"
STUB
    run_scan "$root" FAKE_AWS_CDK=absent CDK_ENUM_PYTHON="$FAKE_BIN/cdk-latest-python"
    [ "$status" -eq 0 ]
    [[ "$output" == *"CDK enum constants:       0"* ]]
    [[ "$output" != *"aws-cdk-lib not importable"* ]]
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    # A named interpreter that cannot import aws_cdk (its install failed) is
    # a skipped check, never a silent fallback to the scan's pinned copy.
    run_scan "$root" FAKE_AWS_CDK=present CDK_ENUM_PYTHON="$BATS_TEST_TMPDIR/absent/python"
    [ "$status" -eq 0 ]
    [[ "$output" == *"CDK enum constants:       (skipped)"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
}

@test "with drift and skipped sections the report carries the incomplete warning and the collapsed skip list" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root" FAKE_AWS=none FAKE_DRIFT=1 FAKE_RUNNER_IMAGES=fail FAKE_AWS_CDK=absent FAKE_RUNAI_API=fail

    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not read the NVIDIA Run:ai API reference"* ]]
    [[ "$output" == *"Run:ai API contract:      (skipped)"* ]]
    [[ "$output" == *"aws-cdk-lib not importable. Install with 'pip install aws-cdk-lib' to enable."* ]]
    [[ "$output" == *"Could not read the actions/runner-images catalog"* ]]
    [[ "$output" == *"CDK enum constants:       (skipped)"* ]]
    [[ "$output" == *"Runner images:            (skipped)"* ]]
    grep -qx 'has_drift=true' "$GITHUB_OUTPUT"
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
    local report
    report="$(report_path)"
    grep -qF -- "> **Incomplete scan.** Zero-count surfaces are provisional, not confirmed current." "$report"
    grep -qF -- "> One or more credential-dependent or optional checks were skipped; see the workflow log." "$report"
    grep -qF -- "| EKS Add-ons | skipped | — |" "$report"
    grep -qF -- "<summary>Skipped checks</summary>" "$report"
    grep -qF -- "- **EKS Add-ons:** No AWS credentials available" "$report"
    grep -qF -- "- **ElastiCache Valkey Engine:** No AWS credentials available" "$report"
    grep -qF -- "- **Dashboard Region Coordinates:** No AWS credentials available" "$report"
    grep -qF -- "- **CDK Enum Constants:** aws-cdk-lib not importable" "$report"
    grep -qF -- "- **Runner Images:** Could not read the actions/runner-images catalog" "$report"
    grep -qF -- "- **NVIDIA Run:ai API:** Could not read the NVIDIA Run:ai API reference" "$report"
    # A zero-count surface in an incomplete scan is provisional, not "up to date".
    grep -qF -- "| Base-image Security Epochs | no drift found (incomplete scan) | — |" "$report"
}

@test "an unreachable network marks every lookup incomplete instead of inventing drift" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root" FAKE_NETWORK=down FAKE_PIP=list-fails FAKE_AWS_ADDON=invalid FAKE_AWS_K8S=fail \
        FAKE_AWS_AURORA=invalid FAKE_AWS_VALKEY=invalid FAKE_REGION_LIST=fail FAKE_AWS_EMR=empty FAKE_AWS_BEDROCK=empty FAKE_AWS_PCS=empty FAKE_HELM=oci-fails FAKE_ACCELERATOR=error

    [ "$status" -eq 0 ]
    [[ "$output" == *"Public Region list lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/global-infrastructure/regions)."* ]]
    [[ "$output" == *"INCOMPLETE: pip list --outdated failed."* ]]
    [[ "$output" == *"INCOMPLETE: PyPI lookup failed or returned an invalid version for build dependency setuptools."* ]]
    [[ "$output" == *"INCOMPLETE: npm registry lookup failed or returned an invalid version for aws-cdk."* ]]
    [[ "$output" == *"INCOMPLETE: Container registry tag lookup failed for docker.io/library/busybox."* ]]
    [[ "$output" == *"INCOMPLETE: Container manifest lookup failed for public.ecr.aws/aws-cli/aws-cli:2.36.41."* ]]
    [[ "$output" == *"INCOMPLETE: Container manifest lookup failed for public.ecr.aws/docker/library/python:3.14.9-slim."* ]]
    [[ "$output" == *"INCOMPLETE: Container manifest lookup failed for xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5."* ]]
    [[ "$output" == *"INCOMPLETE: Helm repository refresh failed for keda (https://kedacore.github.io/charts)."* ]]
    [[ "$output" == *"INCOMPLETE: Helm OCI lookup failed for oci://registry.k8s.io/kueue/charts/kueue."* ]]
    [[ "$output" == *"HyperPod chart lookup failed (aws/sagemaker-hyperpod-cli helm_chart on raw.githubusercontent.com)."* ]]
    [[ "$output" == *"HyperPod health agent:    (skipped)"* ]]
    [[ "$output" == *"EKS add-on lookup failed or returned an invalid version for eks-pod-identity-agent."* ]]
    [[ "$output" == *"EKS Kubernetes version lookup failed: An error occurred (AccessDeniedException)"* ]]
    [[ "$output" == *"Aurora PostgreSQL engine lookup failed or returned an invalid version for major 17."* ]]
    [[ "$output" == *"ElastiCache Valkey engine lookup failed or returned no valid version."* ]]
    [[ "$output" == *"EMR release-label lookup failed or returned an empty response."* ]]
    [[ "$output" == *"Bedrock model lookup failed or returned no active release in the model family of context.bedrock.mission_default_model_id."* ]]
    [[ "$output" == *"Could not read the supported Slurm versions from the AWS PCS User Guide (network, or the page layout changed)."* ]]
    [[ "$output" == *"PCS lifecycle script listing failed or returned no objects (s3://aws-pcs-repo-us-east-1/aws-pcs-node-lifecycle-scripts/)."* ]]
    [[ "$output" == *"INCOMPLETE: Node.js release-schedule lookup failed or returned no active LTS major."* ]]
    [[ "$output" == *"INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin CDK_VERSION."* ]]
    [[ "$output" == *"npm lookup for @anthropic-ai/claude-code failed (network)."* ]]
    [[ "$output" == *"INCOMPLETE: Pre-commit tag lookup failed for https://github.com/astral-sh/ruff-pre-commit (GitHub API: transport error)."* ]]
    [[ "$output" == *"endoflife.date query failed (network or schema change)."* ]]
    [[ "$output" == *"INCOMPLETE: GitHub release lookup failed for Trivy (install-trivy action default) (aquasecurity/trivy) (GitHub API: transport error)."* ]]
    [[ "$output" == *"INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin UV_VERSION (GitHub API: transport error)."* ]]
    [[ "$output" == *"INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin SESSION_MANAGER_PLUGIN_VERSION (GitHub API: transport error)."* ]]
    [[ "$output" == *"INCOMPLETE: kubectl stable-version lookup failed for minor 1.37."* ]]
    [[ "$output" == *"INCOMPLETE: Container registry lookup failed for kindest/node minor 1.37."* ]]
    [[ "$output" == *"Offline accelerator validator failed operationally."* ]]
    [[ "$output" == *"Online accelerator scanner failed operationally."* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
    # The accelerator failures are findings (the report carries them), so drift is reported.
    grep -qx 'has_drift=true' "$GITHUB_OUTPUT"
    local report
    report="$(report_path)"
    grep -qF -- "**Status: OPERATIONAL ERROR.**" "$report"
    grep -qF -- "The deterministic validator exited with status 2." "$report"
    grep -qF -- "The online scanner exited with status 2." "$report"
    grep -qF -- "    boto3 is not installed" "$report"
    grep -qF -- "> Recorded failures: " "$report"
    grep -qF -- "- **Incomplete lookup or parse:** pip list --outdated failed." "$report"
}

@test "a rate-limited GitHub API names the exhausted bucket and the remedy on every GitHub-backed lookup" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root" FAKE_GITHUB=ratelimit

    [ "$status" -eq 0 ]
    local why=" (GitHub API: rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN)."
    # The ten CI-tooling releases, the CRD catalog's main head, the two
    # GitHub-hosted pre-commit hooks and the five GitHub-backed Dockerfile.cli
    # pins all read api.github.com, so all eighteen go incomplete together
    # and every line says the same thing.
    [[ "$output" == *"INCOMPLETE: GitHub release lookup failed for Trivy (install-trivy action default) (aquasecurity/trivy)${why}"* ]]
    [[ "$output" == *"INCOMPLETE: GitHub release lookup failed for kind (kubernetes-sigs/kind)${why}"* ]]
    [[ "$output" == *"INCOMPLETE: GitHub release lookup failed for Crossplane function-go-templating (post-helm-crossplane.yaml) (crossplane-contrib/function-go-templating)${why}"* ]]
    [[ "$output" == *"INCOMPLETE: GitHub commit lookup failed for datreeio/CRDs-catalog main${why}"* ]]
    [[ "$output" == *"INCOMPLETE: GitHub release lookup failed for pip-audit (PIP_AUDIT_VERSION) (pypa/pip-audit)${why}"* ]]
    [[ "$output" == *"INCOMPLETE: GitHub release lookup failed for cfn-lint (CFN_LINT_VERSION) (aws-cloudformation/cfn-lint)${why}"* ]]
    [[ "$output" == *"INCOMPLETE: Pre-commit tag lookup failed for https://github.com/astral-sh/ruff-pre-commit${why}"* ]]
    [[ "$output" == *"INCOMPLETE: Pre-commit tag lookup failed for https://github.com/DavidAnson/markdownlint-cli2${why}"* ]]
    [[ "$output" == *"INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin AWSCLI_VERSION${why}"* ]]
    [[ "$output" == *"INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin DOCKER_VERSION${why}"* ]]
    [[ "$output" == *"INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin BUILDX_VERSION${why}"* ]]
    [[ "$output" == *"INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin UV_VERSION${why}"* ]]
    [[ "$output" == *"INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin SESSION_MANAGER_PLUGIN_VERSION${why}"* ]]
    # Surfaces on other hosts are untouched: the npm-backed CDK pin still
    # resolves, and nothing else went incomplete.
    [[ "$output" != *"Dockerfile.cli pin CDK_VERSION"* ]]
    [[ "$output" == *"Incomplete lookups:       18"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
    # No token was offered, so no request carried one.
    [ "$(grep -c '\[bearer\]' "$CALLS")" = "0" ]
    # A clean-but-incomplete scan writes no drift report; the cause still has
    # to reach the operator through the job summary's incomplete-checks line.
    grep -qx 'has_drift=false' "$GITHUB_OUTPUT"
    [[ "$output" == *"No drift was found in completed checks, but the scan is incomplete."* ]]
    grep -qF -- "rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN" "$GITHUB_STEP_SUMMARY"
}

@test "GITHUB_TOKEN is sent as a bearer token to api.github.com and nowhere else" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root" GITHUB_TOKEN=ghs_scan_token

    [ "$status" -eq 0 ]
    [[ "$output" == *"Incomplete lookups:       0"* ]]
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    grep -q '^curl https://api.github.com/repos/aquasecurity/trivy/releases/latest \[bearer\]$' "$CALLS"
    grep -q '^curl https://api.github.com/repos/astral-sh/ruff-pre-commit/tags?per_page=100 \[bearer\]$' "$CALLS"
    grep -q '^curl https://api.github.com/repos/aws/aws-cli/tags?per_page=20 \[bearer\]$' "$CALLS"
    # Every api.github.com call was authenticated, and the token never left
    # GitHub: the registry, PyPI, endoflife.date and k8s lookups stay anonymous.
    [ "$(grep '^curl https://api.github.com/' "$CALLS" | grep -cv '\[bearer\]$')" = "0" ]
    [ "$(grep -v '^curl https://api.github.com/' "$CALLS" | grep -c '\[bearer\]')" = "0" ]

    # A rate limit hit *with* a token is reported as the token's own bucket, so
    # nobody is told to set a variable that is already set.
    run_scan "$root" GITHUB_TOKEN=ghs_scan_token FAKE_GITHUB=ratelimit
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: GitHub release lookup failed for Trivy (install-trivy action default) (aquasecurity/trivy) (GitHub API: rate limit exceeded for the authenticated token)."* ]]
    [[ "$output" != *"set GITHUB_TOKEN"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
}

@test "a token the GitHub API refuses falls back to an anonymous read and the scan stays complete" {
    # An organisation that blocks the GitHub Actions app answers 403 to a
    # workflow token on its public repositories while an anonymous request
    # succeeds; the release lookup must not be lost to that.
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root" GITHUB_TOKEN=ghs_blocked_by_org FAKE_GITHUB=refuse-token

    [ "$status" -eq 0 ]
    [[ "$output" == *"Incomplete lookups:       0"* ]]
    [[ "$output" != *"token refused"* ]]
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    # Each GitHub URL was tried with the token first and then anonymously.
    grep -q '^curl https://api.github.com/repos/aquasecurity/trivy/releases/latest \[bearer\]$' "$CALLS"
    grep -q '^curl https://api.github.com/repos/aquasecurity/trivy/releases/latest$' "$CALLS"
    grep -q '^curl https://api.github.com/repos/astral-sh/uv/releases/latest \[bearer\]$' "$CALLS"
    grep -q '^curl https://api.github.com/repos/astral-sh/uv/releases/latest$' "$CALLS"
}

@test "the remaining lookup and parse failure branches each degrade as designed" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    # pip cannot install, its listing is not JSON, the k8s API answers with
    # nothing parseable, EMR lists only previews, the online accelerator
    # summary disagrees with its exit status.
    run_scan "$root" FAKE_PIP=install-fails FAKE_AWS_K8S=empty FAKE_AWS_EMR=unparseable FAKE_ACCELERATOR=inconsistent
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: Python dependency installation failed."* ]]
    [[ "$output" == *"EKS Kubernetes version response contained no parseable standard-support versions."* ]]
    [[ "$output" == *"EMR release-label response contained no parseable stable releases."* ]]
    [[ "$output" == *"Online accelerator scan returned an inconsistent result."* ]]
    grep -qF -- "The command exit status disagreed with its JSON drift summary." "$(report_path)"

    build_catalog "$root"
    run_scan "$root" FAKE_PIP=malformed FAKE_ACCELERATOR=malformed
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: pip list --outdated returned malformed JSON."* ]]
    [[ "$output" == *"Online accelerator scan summary could not be parsed."* ]]

    run_scan "$root" FAKE_ACCELERATOR=drift-unparseable
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: Offline accelerator catalog validation: The validator reported drift but emitted no parseable actionable findings."* ]]
    grep -qF -- "The validator reported drift but emitted no parseable actionable findings." "$(report_path)"

    # A new EMR major with no newer patch in the pinned line. It is listed in
    # the Spark-runtime family on the second page, so this also proves the scan
    # pages and ranks across both label families.
    run_scan "$root" FAKE_DRIFT=1 FAKE_EMR_DRIFT=major
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - emr-serverless: emr-7.14.0 -> emr-spark-8.14.0 (new major available)"* ]]

    # Unhealthy companions are drift; missing ones too.
    run_scan "$root" FAKE_COMPANIONS=unhealthy
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - companion memory: deprecated: use the maintained fork instead"* ]]
    [[ "$output" == *"  - companion aws-docs: yanked: 1.0.0"* ]]
    grep -qF -- "| companion memory (npm: @modelcontextprotocol/server-memory) | \`launch-time (unpinned)\` | deprecated: use the maintained fork instead | [registry](https://www.npmjs.com/package/@modelcontextprotocol/server-memory) |" "$(report_path)"
    run_scan "$root" FAKE_COMPANIONS=missing
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - companion memory: missing"* ]]
    [[ "$output" == *"  - companion aws-docs: missing"* ]]
    # A remote companion that is gone or whose host no longer resolves is
    # drift too; its healthy 405 answer above reported nothing.
    run_scan "$root" FAKE_REMOTE_COMPANION=gone
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - companion wiki: gone: HTTP 404"* ]]
    grep -qF -- "| companion wiki (remote) | \`launch-time (unpinned)\` | gone: HTTP 404 |" "$(report_path)"
    run_scan "$root" FAKE_REMOTE_COMPANION=dns
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - companion wiki: unreachable: DNS lookup failed"* ]]
}

@test "an image merge that fails keeps one row per lookup, and a Node.js pin current in its line drops the line column" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"

    # The per-image merge failing leaves the scan incomplete but reports each
    # lookup's row as it came: the ECR Public spelling keeps a row of its own.
    run_scan "$root" FAKE_DRIFT=1 FAKE_MERGE_SPELLINGS=fail
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not merge the image sweep's rows by image."* ]]
    grep -qF -- "| public.ecr.aws/docker/library/python | 3.14.9-slim | 4.14.9-slim |" "$(report_path)"

    # A newer LTS major, while the pinned v24.21.0 is the newest v24 release:
    # no line to report, so the Dockerfile.cli table has no line column.
    build_catalog "$root"
    run_scan "$root" FAKE_DRIFT=1 FAKE_NODE_LINE=current
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - NODE_VERSION: v24.21.0 -> v25.21.0"* ]]
    [[ "$output" != *"NODE_VERSION: v24.21.0 -> v25.21.0 (newest in its line"* ]]
    grep -qxF -- '| `NODE_VERSION` | v24.21.0 | v25.21.0 |' "$(report_path)"
    grep -qxF -- '| `UV_VERSION` | 0.12.11 | 1.12.11 |' "$(report_path)"
}

@test "pre-commit revisions that are not semver are handled: full SHAs pass, mutable refs and other hosts are incomplete" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    cat >> "$root/.pre-commit-config.yaml" <<'YAML'
  - repo: https://github.com/pre-commit/mirrors-mypy
    rev: 0123456789abcdef0123456789abcdef01234567
    hooks:
      - id: mypy
  - repo: https://github.com/adrienverge/yamllint
    rev: main
    hooks:
      - id: yamllint
  - repo: https://gitlab.com/someone/hook
    rev: v1.0.0
    hooks:
      - id: hook
  - repo: local
    hooks:
      - id: local-check
YAML
    build_catalog "$root"
    run_scan "$root"

    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: Unsupported mutable or non-semver pre-commit rev 'main' for https://github.com/adrienverge/yamllint."* ]]
    [[ "$output" == *"INCOMPLETE: Pre-commit tag lookup failed for https://gitlab.com/someone/hook."* ]]
    [[ "$output" != *"mirrors-mypy"* ]]
    ! grep -q 'mirrors-mypy' "$CALLS"
}

@test "version-consistency findings name every copy that disagrees or is missing" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    # ruff: pre-commit ahead of pyproject; npm: package.json behind Dockerfile.cli;
    # CDK CLI: only Dockerfile.cli; Node: .nvmrc removed and Dockerfile.cli on 22;
    # a literal HELM_VERSION reintroduced in a workflow, disagreeing with the
    # installer; KUBECTL_VERSION disagreeing between Dockerfile.cli and installer;
    # CALICO_VERSION pinned twice; a non-exact build-system pin; a Lambda
    # requirements copy behind pyproject; the same digest tag pinned twice;
    # the Slurm smoke Job's Python image refreshed without the TLS sidecar's;
    # a kubernetes Python client one minor behind cdk.json (in the lock too,
    # so only the skew row fires, not lockfile freshness).
    sed -i.bak 's/rev: v0.16.5/rev: v0.17.0/' "$root/.pre-commit-config.yaml"
    sed -i.bak 's/"packageManager": "npm@12.0.2"/"packageManager": "npm@11.0.0"/; s/"aws-cdk": "2.1140.0"/"aws-cdk": "^2"/' "$root/package.json"
    rm -f "$root/.nvmrc"
    sed -i.bak 's/^ARG NODE_VERSION=v24.21.0/ARG NODE_VERSION=v22.0.0/; s/^ARG KUBECTL_VERSION=v1.37.1/ARG KUBECTL_VERSION=v1.37.9/' "$root/Dockerfile.cli"
    cat >> "$root/.github/workflows/lint.yml" <<'YAML'
  stray:
    runs-on: ubuntu-latest
    env:
      HELM_VERSION: "v4.0.0"
      CALICO_VERSION: "v3.29.0"
    steps:
      - run: echo
YAML
    sed -i.bak 's/requires = \["setuptools==84.0.0"\]/requires = ["setuptools>=84"]/; s/dependencies = \["boto3==1.40.0"\]/dependencies = ["boto3==1.40.0", "kubernetes==36.0.3"]/' "$root/pyproject.toml"
    printf 'boto3==1.40.0\nkubernetes==36.0.3\nruff==0.16.5\n' > "$root/requirements-lock.txt"
    printf 'boto3==1.39.0\n' > "$root/lambda/helm-installer/requirements.txt"
    printf 'kind: Pod\nspec:\n  containers:\n    - image: public.ecr.aws/docker/library/busybox:1.38.0@sha256:%s\n' "$DIGEST_A" > "$root/scripts/live_release_validation/manifests/second.yaml"
    sed -i.bak "s/@sha256:${DIGEST_A}/@sha256:${DIGEST_B}/" "$root/scripts/live_release_validation/manifests/slurm-smoke.yaml"
    rm -f "$root"/*.bak "$root"/.pre-commit-config.yaml.bak "$root"/scripts/live_release_validation/manifests/*.bak
    build_catalog "$root"
    run_scan "$root"

    [ "$status" -eq 0 ]
    # Every row but the npm-management one comes from check_version_pins.py,
    # whose own tests cover each rule; here they must reach the log, the
    # report table and the findings document unchanged.
    [[ "$output" == *"  - ruff (pyproject / pre-commit / lint action): 0.16.5 in pyproject.toml [dev], .github/workflows/lint.yml (job ruff, step 2); 0.17.0 in .pre-commit-config.yaml (astral-sh/ruff-pre-commit rev)"* ]]
    [[ "$output" == *"  - Node.js major (runtime / packages / dev container): 24 in gco/stacks/constants.py LAMBDA_NODEJS_RUNTIME, package.json engines.node; 22 in Dockerfile.cli ARG NODE_VERSION; missing from .nvmrc"* ]]
    [[ "$output" == *"  - npm (packageManager / dev container): 11.0.0 in package.json packageManager; 12.0.2 in Dockerfile.cli ARG NPM_VERSION"* ]]
    [[ "$output" == *"  - AWS CDK CLI (package / dev container): 2.1140.0 in Dockerfile.cli ARG CDK_VERSION; missing from package.json devDependencies.aws-cdk"* ]]
    [[ "$output" == *"  - npm dependency management: package.json: devDependencies.aws-cdk must use an exact version pin"* ]]
    [[ "$output" == *"  - CALICO_VERSION (across workflows): v3.30.0 in .github/workflows/integration-tests.yml; v3.29.0 in .github/workflows/lint.yml (job stray)"* ]]
    [[ "$output" == *"  - HELM_VERSION (literal workflow copy reintroduced): v4.0.0 in .github/workflows/lint.yml (job stray); derive it from lambda/helm-installer/Dockerfile pins v4.2.4"* ]]
    [[ "$output" == *"  - KUBECTL_VERSION (helm-installer Dockerfile / Dockerfile.cli): v1.37.1 in lambda/helm-installer/Dockerfile; v1.37.9 in Dockerfile.cli ARG KUBECTL_VERSION"* ]]
    [[ "$output" == *"  - build-system requires (pyproject.toml): 'setuptools>=84' must be an exact ==X.Y.Z pin"* ]]
    [[ "$output" == *"  - kubernetes Python client (pyproject.toml / cdk.json): kubernetes==36.0.3 is one minor behind EKS 1.37; pin kubernetes==37.x once a stable release is on PyPI"* ]]
    grep -qF -- "| kubernetes Python client (pyproject.toml / cdk.json) | kubernetes==36.0.3 is one minor behind EKS 1.37; pin kubernetes==37.x once a stable release is on PyPI |" "$(report_path)"
    [[ "$output" == *"  - Lambda runtime pins: lambda/helm-installer/requirements.txt: boto3==1.39.0 must match pyproject.toml 1.40.0"* ]]
    [[ "$output" == *"  - Image digest copies: public.ecr.aws/docker/library/busybox: tag 1.38.0 has 2 digests: 11111111… in scripts/live_release_validation/manifests/second.yaml, 22222222… in scripts/live_release_validation/manifests/smoke.yaml"* ]]
    [[ "$output" == *"  - ENDPOINT_TLS_PROXY_IMAGE (TLS sidecar / smoke manifests): python:3.14.9-slim@sha256:${DIGEST_A} in gco/services/inference_monitor_tls.py ENDPOINT_TLS_PROXY_IMAGE; python:3.14.9-slim@sha256:${DIGEST_B} in scripts/live_release_validation/manifests/slurm-smoke.yaml"* ]]
    grep -qx 'has_drift=true' "$GITHUB_OUTPUT"
    grep -qF -- "## Version Consistency" "$(report_path)"
    grep -qF -- "| Lambda runtime pins | lambda/helm-installer/requirements.txt: boto3==1.39.0 must match pyproject.toml 1.40.0 |" "$(report_path)"
    [[ "$output" == *"Version consistency:      13"* ]]
    local findings
    findings="$(findings_path)"
    [ "$(jq -r '.surfaces[] | select(.surface == "Version Consistency") | .count' "$findings")" = "13" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "Version Consistency") | .findings[] | select(.what == "npm (packageManager / dev container)") | .pinned_values' "$findings")" = "11.0.0 in package.json packageManager; 12.0.2 in Dockerfile.cli ARG NPM_VERSION" ]
}

@test "a kind node image pinned by tag alone is a consistency finding, and its tag is still checked" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    sed -i.bak 's|node_image: "kindest/node:v1.37.0@sha256:[0-9a-f]*"|node_image: "kindest/node:v1.37.0"|' "$root/.github/workflows/integration-tests.yml"
    rm -f "$root/.github/workflows/integration-tests.yml.bak"
    grep -q 'node_image: "kindest/node:v1.37.0"$' "$root/.github/workflows/integration-tests.yml"
    build_catalog "$root"
    run_scan "$root" FAKE_DRIFT=1

    [ "$status" -eq 0 ]
    # The tag half still rides the same-minor patch check, from the tag itself
    # rather than from the text after the last colon.
    [[ "$output" == *"  - kind node image (kindest/node): v1.37.0 -> v1.37.1"* ]]
    [[ "$output" != *"INCOMPLETE: Container registry lookup failed for kindest/node"* ]]
    # No digest to bind, so no manifest lookup, and no false digest row.
    [ "$(grep -c '^skopeo inspect --retry-times 3 --raw docker://kindest/node' "$CALLS")" = "0" ]
    [[ "$output" != *"kindest/node:v1.37.0: committed digest does not match"* ]]
    # The missing digest is the finding.
    [[ "$output" == *"  - kind node image (integration-tests.yml): kindest/node:v1.37.0 is not pinned by digest"* ]]
    grep -qF -- "| kind node image (integration-tests.yml) | kindest/node:v1.37.0 is not pinned by digest; use the kindest/node:<tag>@sha256:<digest> reference from the kind release notes |" "$(report_path)"
    grep -qx 'has_drift=true' "$GITHUB_OUTPUT"
}

@test "stale security epochs, expiring suppressions and a stale lockfile are reported with their numbers" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    sed -i.bak 's/^ARG APT_SECURITY_EPOCH=.*/ARG APT_SECURITY_EPOCH=2020-01-01/' "$root/Dockerfile.cli"
    printf 'FROM python:3.14.9-slim AS builder\nARG APT_SECURITY_EPOCH=2020-01-02\n' > "$root/Dockerfile.dashboard"
    mkdir -p "$root/lambda/tls-certificate-manager"
    printf 'FROM public.ecr.aws/lambda/python:3.14\nARG DNF_SECURITY_EPOCH=2020-01-03\n' > "$root/lambda/tls-certificate-manager/Dockerfile"
    printf 'CVE-2026-0002 exp:%s justification\n' "$(date +%Y-%m-%d)" > "$root/.github/config/.trivyignore"
    printf 'boto3==1.39.0\nruff==0.16.5\n' > "$root/requirements-lock.txt"
    rm -f "$root"/*.bak
    build_catalog "$root"
    run_scan "$root" SECURITY_EPOCH_STALE_DAYS=45 SUPPRESSION_EXPIRY_WARN_DAYS=30

    [ "$status" -eq 0 ]
    [[ "$output" == *"  - Dockerfile.cli (APT_SECURITY_EPOCH): 2020-01-01 ("*" days old)"* ]]
    [[ "$output" == *"  - Dockerfile.dashboard (APT_SECURITY_EPOCH): 2020-01-02 ("*" days old)"* ]]
    [[ "$output" == *"  - lambda/tls-certificate-manager/Dockerfile (DNF_SECURITY_EPOCH): 2020-01-03 ("*" days old)"* ]]
    [[ "$output" == *"  - .trivyignore: CVE-2026-0002 expires "*" (0 days)"* ]]
    [[ "$output" == *"  - direct dep version mismatch: boto3==1.40.0 (lock has 1.39.0)"* ]]
    local report
    report="$(report_path)"
    grep -qF -- "## Base-image Security Epochs" "$report"
    grep -qF -- "## Suppression Expiries" "$report"
    grep -qF -- "## Lockfile Freshness" "$report"
    grep -qF -- "| \`boto3\` | \`1.40.0\` | \`1.39.0\` |" "$report"

    # A direct dependency absent from the lock, and an unparseable lock.
    printf 'ruff==0.16.5\n' > "$root/requirements-lock.txt"
    run_scan "$root"
    [[ "$output" == *"  - direct dep missing from requirements-lock.txt: boto3==1.40.0"* ]]
    rm -f "$root/requirements-lock.txt"
    run_scan "$root"
    [[ "$output" == *"INCOMPLETE: Lockfile freshness validation failed; inspect its error above."* ]]
}

@test "an empty directory trips every missing-file branch in one pass" {
    local root="$BATS_TEST_TMPDIR/empty"
    mkdir -p "$root"
    build_catalog "$root"
    run_scan "$root" FAKE_PIP=install-fails

    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: Could not enumerate optional dependency groups from pyproject.toml."* ]]
    [[ "$output" == *"INCOMPLETE: Python dependency installation failed and optional groups could not be enumerated."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse direct Python dependencies from pyproject.toml."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse [build-system] requirements from pyproject.toml."* ]]
    [[ "$output" == *"INCOMPLETE: Could not enumerate repository-owned npm package manifests."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse Helm chart value images."* ]]
    [[ "$output" == *"INCOMPLETE: Could not read the default images from gco/stacks/default_images.json."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse an immutable AWS_CLI_IMAGE from gco/services/inference_monitor_deployments.py."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse an immutable ENDPOINT_TLS_PROXY_IMAGE from gco/services/inference_monitor_tls.py."* ]]
    [[ "$output" == *"INCOMPLETE: No digest-pinned smoke images found under scripts/live_release_validation/manifests/."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse the Crossplane function-go-templating package from post-helm-crossplane.yaml."* ]]
    [[ "$output" == *"INCOMPLETE: lambda/helm-installer/charts.yaml is missing."* ]]
    [[ "$output" == *"Could not read EKS add-on pins from gco/stacks/regional_stack.py."* ]]
    [[ "$output" == *"Could not read AURORA_POSTGRES_VERSION from gco/stacks/constants.py."* ]]
    [[ "$output" == *"Could not read VALKEY_MAJOR_ENGINE_VERSION from gco/stacks/constants.py."* ]]
    [[ "$output" == *"Could not read REGION_COORDINATES from cli/dashboard/regions.py."* ]]
    [[ "$output" == *"Could not read the EMR Serverless release-label pin from gco/stacks/constants.py."* ]]
    [[ "$output" == *"Could not read PCS_SUPPORTED_SLURM_VERSIONS and the managed slurm_version default from gco/pcs_config.py."* ]]
    [[ "$output" == *"Could not read the PCS lifecycle script pins from gco/stacks/pcs_cluster.py."* ]]
    [[ "$output" == *"Could not read the DaemonSet instance-type lists from lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml."* ]]
    [[ "$output" == *"PCS Slurm versions:       (skipped)"* ]]
    [[ "$output" == *"HyperPod health agent:    (skipped)"* ]]
    [[ "$output" == *"Could not read context.bedrock.mission_default_model_id from cdk.json."* ]]
    [[ "$output" == *"INCOMPLETE: Dockerfile.cli is missing."* ]]
    [[ "$output" == *"cli/autopilot.py not found."* ]]
    [[ "$output" == *"INCOMPLETE: .pre-commit-config.yaml is missing."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse the current or latest Lambda Python runtime enum."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse the current or latest Lambda Node.js runtime enum."* ]]
    [[ "$output" == *"Could not parse LAMBDA_PYTHON_RUNTIME for the Python release comparison."* ]]
    [[ "$output" == *"Could not parse .ruby-version for the Ruby release comparison."* ]]
    [[ "$output" == *"Could not parse SLURM_IMAGE_TAG from gco/slurm_config.py for the Ubuntu LTS comparison."* ]]
    [[ "$output" == *"Ubuntu LTS base:          (skipped)"* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse the committed version pin for Trivy (install-trivy action default)."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse the kubectl pin from lambda/helm-installer/Dockerfile."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse the kind node-image pin from integration-tests.yml."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse CRD_CATALOG_COMMIT from .github/scripts/validate_k8s_manifests.py."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse the committed version pin for pip-audit (PIP_AUDIT_VERSION)."* ]]
    [[ "$output" == *"  - build-system requires (pyproject.toml): missing or unparseable"* ]]
    [[ "$output" == *"  - Lambda runtime pins: pyproject.toml: missing or unparseable, cannot verify Lambda pins"* ]]
    [[ "$output" == *"INCOMPLETE: Lockfile freshness validation failed; inspect its error above."* ]]
    grep -qx 'has_drift=true' "$GITHUB_OUTPUT"
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
}

@test "a chart entry the parser cannot complete and an addon lookup that fails midway stop their sections" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    cat >> "$root/lambda/helm-installer/charts.yaml" <<'YAML'
  broken:
    repo_url: https://example.invalid/charts
YAML
    build_catalog "$root"
    run_scan "$root" FAKE_AWS_ADDON=invalid
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: Helm chart parser emitted an incomplete record from lambda/helm-installer/charts.yaml."* ]]
    [[ "$output" == *"EKS add-on lookup failed or returned an invalid version for eks-pod-identity-agent."* ]]
    # The add-on section stops at its first bad answer; the EKS version
    # section's per-minor kube-proxy lookup is its own call and degrades as
    # an incomplete lookup rather than a verdict.
    [ "$(grep '^aws eks describe-addon-versions' "$CALLS" | grep -vc -- '--addon-name kube-proxy --kubernetes-version 1.36')" -eq 1 ]
    [[ "$output" == *"INCOMPLETE: kube-proxy add-on lookup for EKS 1.36 failed or returned an invalid version."* ]]
    [[ "$output" != *"kube-proxy@1.36:"* ]]

    # A chart the index search knows nothing about (the catalog still
    # describes the previous charts.yaml, so the fake index has no entry).
    printf 'charts:\n  ghost:\n    repo_url: https://example.invalid/charts\n    chart: ghost\n    version: 1.0.0\n' > "$root/lambda/helm-installer/charts.yaml"
    run_scan "$root"
    [[ "$output" == *"INCOMPLETE: Helm chart lookup failed for ghost/ghost."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse Helm chart value images."* ]]
}

@test "the real repository scans end to end against the faked upstreams" {
    # The shapes the scan meets in production. Whether this tree has drift of
    # its own is not this test's business, only that every section runs to a
    # verdict against pins the fakes report as current; a run with every
    # upstream one release newer exercises the same sections' drift paths.
    build_catalog "$REPO_ROOT"
    run_scan "$REPO_ROOT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"=== Checking version consistency ==="* ]]
    [[ "$output" == *"=== Summary ==="* ]]
    [[ "$output" != *"INCOMPLETE:"* ]]
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    grep -q '^skopeo list-tags --retry-times 3 docker://docker.io/vllm/vllm-openai' "$CALLS"
    grep -q '^curl https://registry.npmjs.org/@aws-sdk%2F' "$CALLS"

    run_scan "$REPO_ROOT" FAKE_DRIFT=1
    [ "$status" -eq 0 ]
    grep -qx 'has_drift=true' "$GITHUB_OUTPUT"
    [[ "$output" == *"Found "*" outdated Python package(s)"* ]]
    # A newer vLLM, SGLang or Triton release reaches the report from the pins.
    local name ref
    for name in vllm sglang triton; do
        ref="$(jq -r --arg name "$name" '.images[$name] | "\(.repository):\(.tag)"' \
            "$REPO_ROOT/gco/stacks/default_images.json")"
        [[ "$output" == *"  - ${ref} -> "* ]]
    done
    local report
    report="$(report_path)"
    grep -qF -- "## Docker Images" "$report"
    grep -qF -- "## Helm Charts" "$report"
    grep -qF -- "## GCO Autopilot Pins" "$report"
}

@test "no drift with every optional section skipped lists each skip in the all-clear summary" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    rm -f "$root/cli/autopilot.py"
    build_catalog "$root"
    run_scan "$root" FAKE_AWS=none FAKE_AWS_CDK=absent FAKE_RUNNER_IMAGES=fail FAKE_ENDOFLIFE=down FAKE_HMA=fail FAKE_RUNAI_API=fail

    [ "$status" -eq 0 ]
    [[ "$output" == *"cli/autopilot.py not found."* ]]
    [[ "$output" == *"HyperPod health agent:    (skipped)"* ]]
    [[ "$output" == *"Python release:           (skipped)"* ]]
    [[ "$output" == *"Ruby release:             (skipped)"* ]]
    [[ "$output" == *"Ubuntu LTS base:          (skipped)"* ]]
    [[ "$output" == *"GCO autopilot pins:       (skipped)"* ]]
    [[ "$output" == *"No drift was found in completed checks, but the scan is incomplete."* ]]
    grep -qx 'has_drift=false' "$GITHUB_OUTPUT"
    local notes
    notes="$(grep '_Incomplete or skipped checks:' "$GITHUB_STEP_SUMMARY")"
    [[ "$notes" == *"GCO autopilot pins skipped: cli/autopilot.py not found."* ]]
    [[ "$notes" == *"CDK enums skipped: aws-cdk-lib not importable."* ]]
    [[ "$notes" == *"Valkey engine skipped: No AWS credentials available (scan needs elasticache:DescribeCacheEngineVersions)."* ]]
    [[ "$notes" == *"Dashboard Region coordinates skipped: No AWS credentials available (scan needs ssm:GetParametersByPath on /aws/service/global-infrastructure/regions)."* ]]
    [[ "$notes" == *"Python release skipped: endoflife.date query failed"* ]]
    [[ "$notes" == *"Ruby release skipped: endoflife.date query failed"* ]]
    [[ "$notes" == *"Ubuntu LTS base skipped: endoflife.date query failed"* ]]
    [[ "$notes" == *"Runner images skipped: Could not read the actions/runner-images catalog"* ]]
    [[ "$notes" == *"Run:ai API contract skipped: Could not read the NVIDIA Run:ai API reference"* ]]
    [[ "$notes" == *"HyperPod health agent skipped: HyperPod chart lookup failed"* ]]
    [[ "$notes" != *"Incomplete checks:"* ]]
}

@test "files that exist but hold no pins, and lookups the registry cannot place, are reported by name" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    printf 'FROM python:3.14.7-slim\n' > "$root/Dockerfile.cli"
    printf 'repos: []\n' > "$root/.pre-commit-config.yaml"
    printf 'not_charts: {}\n' > "$root/lambda/helm-installer/charts.yaml"
    printf 'COMPANION_MCP_SERVERS = ()\n' > "$root/cli/autopilot.py"
    # Digest-pinned references the tag/digest splitter cannot take apart.
    printf 'AWS_CLI_IMAGE = ":x:2.0@sha256:%s"\n' "$DIGEST_A" > "$root/gco/services/inference_monitor_deployments.py"
    printf 'ENDPOINT_TLS_PROXY_IMAGE = (\n    ":x:3.14@"\n    "sha256:%s"\n)\n' "$DIGEST_A" > "$root/gco/services/inference_monitor_tls.py"
    build_catalog "$root"
    run_scan "$root" FAKE_SKOPEO=unlisted FAKE_PIP_FILTER=fail

    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: Could not parse or filter pip's outdated-package response."* ]]
    [[ "$output" == *"INCOMPLETE: Pinned tag 1.38.0 is no longer listed by docker.io/library/busybox."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse an immutable image reference from gco/services/inference_monitor_deployments.py."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse an immutable image reference from gco/services/inference_monitor_tls.py."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse Helm chart pins from lambda/helm-installer/charts.yaml."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse tooling pins from Dockerfile.cli."* ]]
    [[ "$output" == *"CLAUDE_CODE_VERSION not found in cli/autopilot.py."* ]]
    [[ "$output" == *"INCOMPLETE: Could not parse hook pins from .pre-commit-config.yaml."* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
}

@test "the Ubuntu LTS base check only moves to a variant the registry publishes, and says why it stays put" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"

    # A newer LTS is adoptable, but the registry does not carry the pinned
    # Slurm version on it (FAKE_SKOPEO=unlisted answers a bare tag list):
    # nothing to move to, so no finding and the scan stays complete here.
    run_scan "$root" FAKE_DRIFT=1 FAKE_SKOPEO=unlisted
    [ "$status" -eq 0 ]
    [[ "$output" == *"Ubuntu 25.04 LTS is adoptable, but ghcr.io/slinkyproject/slurmd does not publish 26.05.5-ubuntu25.04 yet; nothing to move to."* ]]
    [[ "$output" == *"Ubuntu LTS base:          0"* ]]
    [[ "$output" != *"SLURM_IMAGE_TAG (gco/slurm_config.py):"* ]]

    # The registry does not answer: an incomplete lookup, not a verdict.
    run_scan "$root" FAKE_DRIFT=1 FAKE_SKOPEO=fail
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: Container registry tag lookup failed for ghcr.io/slinkyproject/slurmd (Ubuntu LTS comparison)."* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"

    # charts.yaml no longer names a slurmd image to probe: a skip by name.
    printf 'charts:\n  keda:\n    repo_url: https://kedacore.github.io/charts\n    chart: keda\n    version: 2.20.2\n    values:\n      image:\n        registry: ghcr.io\n        repository: kedacore/keda\n        tag: 2.20.2\n' > "$root/lambda/helm-installer/charts.yaml"
    build_catalog "$root"
    run_scan "$root" FAKE_DRIFT=1
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not find the slurmd image repository in lambda/helm-installer/charts.yaml for the Ubuntu LTS comparison."* ]]
    [[ "$output" == *"Ubuntu LTS base:          (skipped)"* ]]
    grep -q '^- \*\*Ubuntu LTS Base:\*\* Could not find the slurmd image repository' "$(report_path)"

    # A Rocky-based pin is not an Ubuntu variant: nothing to compare, not a
    # skip, and endoflife.date is not even consulted.
    printf 'SLURM_IMAGE_TAG = "26.05.5-rockylinux9"\n' > "$root/gco/slurm_config.py"
    build_catalog "$root"
    : > "$CALLS"
    run_scan "$root"
    [ "$status" -eq 0 ]
    [[ "$output" == *"SLURM_IMAGE_TAG 26.05.5-rockylinux9 is not an Ubuntu variant; nothing to compare."* ]]
    [[ "$output" == *"Ubuntu LTS base:          0"* ]]
    ! grep -q 'curl https://endoflife.date/api/ubuntu.json' "$CALLS"
}

@test "the PCS checks report EOL, retired and new Slurm versions, new script majors, and degrade by name" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"

    # The default version's EOL inside the warning window is an act-soon row
    # pointing at the newest listed version; nothing else moves.
    run_scan "$root" FAKE_PCS_SLURM=eol
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - pcs.managed.slurm_version default 25.11: EOL "*" (30 days)"* ]]
    [[ "$output" == *"PCS Slurm versions:       1"* ]]
    grep -qF -- "| pcs.managed.slurm_version default (gco/pcs_config.py) | 25.11 | EOL " "$(report_path)"
    grep -qF -- " (30 days) | move the default to 26.05 |" "$(report_path)"
    grep -qF -- "slurmrestd OpenAPI plugin version every GCO" "$(report_path)"

    # A supported version the tuple lacks whose EOL is inside the window is
    # not suggested: the 2026-11-30 scan suggested adding 25.05 on its EOL day.
    run_scan "$root" FAKE_PCS_SLURM=expiring
    [ "$status" -eq 0 ]
    [[ "$output" == *"  PCS_SUPPORTED_SLURM_VERSIONS: 20.99 is supported upstream but not suggested: EOL "*" (30 days, within 180)"* ]]
    [[ "$output" != *"20.99 is supported upstream (EOL"* ]]
    [[ "$output" == *"PCS Slurm versions:       0"* ]]
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    # A listed version the guide has retired (the fixture's oldest, which is
    # also the default) is a remove-and-move row.
    run_scan "$root" FAKE_PCS_SLURM=unsupported
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - PCS_SUPPORTED_SLURM_VERSIONS: 25.11 is no longer supported upstream (EOL 2021-06-30)"* ]]
    grep -qF -- "| PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py) | 25.11 | unsupported upstream (EOL 2021-06-30) | remove it and move the default to 26.05 |" "$(report_path)"

    # A new major of a lifecycle script with no newer patch in the pinned line.
    run_scan "$root" FAKE_DRIFT=1 FAKE_PCS_DRIFT=major
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - PCS_MOUNT_EFS_SCRIPT: mount-efs-v1.0.0.sh -> mount-efs-v2.0.0.sh (new major available)"* ]]
    grep -qF -- "| PCS_MOUNT_FSX_SCRIPT (gco/stacks/pcs_cluster.py) | mount-fsx-lustre-v1.0.0.sh | mount-fsx-lustre-v2.0.0.sh (new major available) |" "$(report_path)"

    # The guide answers without its tables: a skip, not a verdict. The AMI
    # lookups failing after a good script listing skip the section too.
    run_scan "$root" FAKE_PCS_SLURM=no-table FAKE_AWS_PCS_AMI=fail
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not read the supported Slurm versions from the AWS PCS User Guide (network, or the page layout changed)."* ]]
    [[ "$output" == *"PCS AMI family lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/pcs/ami, ec2 describe-images aws-pcs-sample_ami-*)."* ]]
    [[ "$output" == *"PCS Slurm versions:       (skipped)"* ]]
    [[ "$output" == *"PCS scripts and AMIs:     (skipped)"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
    local notes
    notes="$(grep '_Incomplete or skipped checks:' "$GITHUB_STEP_SUMMARY")"
    [[ "$notes" == *"PCS Slurm versions skipped: Could not read the supported Slurm versions"* ]]
    [[ "$notes" == *"PCS scripts and AMIs skipped: PCS AMI family lookup failed"* ]]

    # The bucket refuses the listing; with drift elsewhere the report carries
    # the skip in its collapsed list.
    run_scan "$root" FAKE_DRIFT=1 FAKE_AWS_PCS=fail
    [ "$status" -eq 0 ]
    [[ "$output" == *"PCS lifecycle script listing failed or returned no objects (s3://aws-pcs-repo-us-east-1/aws-pcs-node-lifecycle-scripts/)."* ]]
    grep -qF -- "- **PCS Lifecycle Scripts and AMIs:** PCS lifecycle script listing failed" "$(report_path)"
    grep -qF -- "| PCS Lifecycle Scripts and AMIs | skipped | — |" "$(report_path)"

    # A bucket that lists only the moving aliases has nothing immutable to
    # compare against.
    run_scan "$root" FAKE_AWS_PCS=aliases-only
    [ "$status" -eq 0 ]
    [[ "$output" == *"The listing of s3://aws-pcs-repo-us-east-1/aws-pcs-node-lifecycle-scripts/ carries no immutable mount-efs script."* ]]

    # A pin on the moving alias is itself the finding the section refuses to
    # rank: it is reported by name as a skip.
    sed -i.bak 's/^PCS_MOUNT_FSX_SCRIPT = .*/PCS_MOUNT_FSX_SCRIPT = "mount-fsx-lustre-v1-latest.sh"/' "$root/gco/stacks/pcs_cluster.py"
    build_catalog "$root"
    run_scan "$root"
    [ "$status" -eq 0 ]
    [[ "$output" == *"PCS_MOUNT_FSX_SCRIPT (mount-fsx-lustre-v1-latest.sh) is not an immutable <name>-vX.Y.Z.sh lifecycle script pin."* ]]
    mv "$root/gco/stacks/pcs_cluster.py.bak" "$root/gco/stacks/pcs_cluster.py"

    # The lookup Lambda's name patterns gone: a skip by file name.
    rm -f "$root/lambda/pcs-lookup/handler.py"
    build_catalog "$root"
    run_scan "$root"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not read the PCS AMI name patterns from lambda/pcs-lookup/handler.py."* ]]
    [[ "$output" == *"PCS scripts and AMIs:     (skipped)"* ]]
}

@test "the HyperPod agent check reports retired types and a moved account, and degrades by name" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"

    # Upstream dropped the head of each list: a removal per DaemonSet, nothing
    # else moves, and the readme's tag is not compared (the chart default is).
    run_scan "$root" FAKE_HMA=retire
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - health-monitoring-agent instance types: 2 -> 1 (remove ml.p5.48xlarge)"* ]]
    [[ "$output" == *"  - health-monitoring-agent-non-nvidia instance types: 2 -> 1 (remove ml.trn1.32xlarge)"* ]]
    [[ "$output" == *"HyperPod health agent:    2"* ]]
    [[ "$output" != *"HEALTH_MONITORING_AGENT_TAG:"* ]]
    grep -qF -- "| health-monitoring-agent-non-nvidia nodeAffinity (51-hyperpod-health-monitoring-agent.yaml) | 2 instance types | 1 instance types | remove ml.trn1.32xlarge |" "$(report_path)"

    # A Region whose ECR account moved is an update, not an add-and-remove.
    run_scan "$root" FAKE_HMA=account-moved
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - HEALTH_MONITORING_AGENT_ACCOUNTS: 2 -> 2 Regions (update the account for us-east-1)"* ]]
    [[ "$output" == *"HyperPod health agent:    1"* ]]
    grep -qF -- "| HEALTH_MONITORING_AGENT_ACCOUNTS (gco/hyperpod_config.py) | 2 Regions | 2 Regions | update the account for us-east-1 |" "$(report_path)"

    # A Region the readme no longer publishes to is a removal.
    run_scan "$root" FAKE_HMA=region-dropped
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - HEALTH_MONITORING_AGENT_ACCOUNTS: 2 -> 1 Regions (remove eu-west-1)"* ]]
    [[ "$output" == *"HyperPod health agent:    1"* ]]
    grep -qF -- "| HEALTH_MONITORING_AGENT_ACCOUNTS (gco/hyperpod_config.py) | 2 Regions | 1 Regions | remove eu-west-1 |" "$(report_path)"

    # A chart whose layout no longer carries the lists is a skip, not a verdict.
    run_scan "$root" FAKE_HMA=no-lists
    [ "$status" -eq 0 ]
    [[ "$output" == *"The HyperPod chart answered without its instance-type lists, default image tag or Region list (the chart layout changed)."* ]]
    [[ "$output" == *"HyperPod health agent:    (skipped)"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
    grep -q '_Incomplete or skipped checks: .*HyperPod health agent skipped: The HyperPod chart answered without' "$GITHUB_STEP_SUMMARY"

    # The files refused; with drift elsewhere the report carries the skip in
    # its collapsed list and the summary table.
    run_scan "$root" FAKE_DRIFT=1 FAKE_HMA=fail
    [ "$status" -eq 0 ]
    [[ "$output" == *"HyperPod chart lookup failed (aws/sagemaker-hyperpod-cli helm_chart on raw.githubusercontent.com)."* ]]
    grep -qF -- "- **HyperPod Health Monitoring Agent:** HyperPod chart lookup failed" "$(report_path)"
    grep -qF -- "| HyperPod Health Monitoring Agent | skipped | — |" "$(report_path)"

    # Reordering a list is not drift: the lists compare as sets.
    "$REAL_PYTHON3" - "$root/lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
text = text.replace("                      - ml.p5.48xlarge\n                      - ml.g5.xlarge\n",
                    "                      - ml.g5.xlarge\n                      - ml.p5.48xlarge\n")
open(path, "w", encoding="utf-8").write(text)
PY
    run_scan "$root"
    [ "$status" -eq 0 ]
    [[ "$output" == *"HyperPod health agent:    0"* ]]

    # The config pins gone: a skip by file name.
    rm -f "$root/gco/hyperpod_config.py"
    build_catalog "$root"
    run_scan "$root"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Could not read HEALTH_MONITORING_AGENT_TAG and HEALTH_MONITORING_AGENT_ACCOUNTS from gco/hyperpod_config.py."* ]]
    [[ "$output" == *"HyperPod health agent:    (skipped)"* ]]
}

@test "the HyperPod EKS minor check names the minor a HyperPod Region runs, the kube-proxy pin it lacks or should retire, the vpc-cni and coredns pins it does not publish, and degrades by name" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"

    # HyperPod's node AMIs stop one minor short of cdk.json's. The lag is a
    # standing consistency fact, not drift; that minor has its kube-proxy
    # pin, so the EKS version section has nothing to add.
    run_scan "$root" FAKE_HYPERPOD_AMI=trailing
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - HyperPod EKS minor vs cdk.json: HyperPod node AMIs stop at 1.36, cdk.json pins 1.37"* ]]
    [[ "$output" == *"EKS Kubernetes version:   0"* ]]
    [[ "$output" != *"kube-proxy@"* ]]
    [[ "$output" != *"INCOMPLETE:"* ]]
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    grep -qx 'has_drift=true' "$GITHUB_OUTPUT"
    grep -qF -- "| SageMaker HyperPod EKS minor (cdk.json / HyperPod node AMIs) | HyperPod node AMIs stop at 1.36; cdk.json kubernetes_version is 1.37. A Region with HyperPod on runs 1.36 (gco release validate --kubernetes-version 1.36) |" "$(report_path)"
    local findings
    findings="$(findings_path)"
    [ "$(jq -r '.surfaces[] | select(.surface == "Version Consistency") | .count' "$findings")" = "1" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "Version Consistency") | .findings[0].what' "$findings")" = "SageMaker HyperPod EKS minor (cdk.json / HyperPod node AMIs)" ]
    # The single vpc-cni and coredns pins were checked against the minor a
    # HyperPod Region runs (the list of builds EKS publishes for it), and
    # only those two: the five platform add-ons and kube-proxy are not
    # asked about in that form.
    grep -q -- '^aws eks describe-addon-versions --addon-name vpc-cni --kubernetes-version 1.36 --query addons\[0\].addonVersions\[\].addonVersion' "$CALLS"
    grep -q -- '^aws eks describe-addon-versions --addon-name coredns --kubernetes-version 1.36 --query addons\[0\].addonVersions\[\].addonVersion' "$CALLS"
    [ "$(grep -c -- 'addonVersions\[\].addonVersion' "$CALLS")" -eq 2 ]
    [[ "$output" != *"is not published for EKS"* ]]

    # A pin cdk.json's minor publishes and HyperPod's does not would fail
    # CreateAddon on a HyperPod Region: both pins are rows naming the minor,
    # its newest build and its support end; the kube-proxy pin, published
    # per minor and checked above, is untouched.
    run_scan "$root" FAKE_HYPERPOD_AMI=trailing FAKE_ADDON_MINOR=unpublished
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - vpc-cni@1.36: v1.23.0-eksbuild.1 is not published for EKS 1.36, the newest minor HyperPod supports; that minor's newest is v2.23.0-eksbuild.1"* ]]
    [[ "$output" == *"  - coredns@1.36: v1.14.0-eksbuild.1 is not published for EKS 1.36, the newest minor HyperPod supports; that minor's newest is v2.14.0-eksbuild.1"* ]]
    [[ "$output" == *"EKS Kubernetes version:   2"* ]]
    [[ "$output" != *"kube-proxy@"* ]]
    [[ "$output" != *"INCOMPLETE:"* ]]
    grep -qF -- "| \`vpc-cni@1.36\` | v1.23.0-eksbuild.1 | not published for EKS 1.36 (the newest minor HyperPod supports); that minor's newest is v2.23.0-eksbuild.1 | 2026-09-15 |" "$(report_path)"
    grep -qF -- "| \`coredns@1.36\` | v1.14.0-eksbuild.1 | not published for EKS 1.36 (the newest minor HyperPod supports); that minor's newest is v2.14.0-eksbuild.1 | 2026-09-15 |" "$(report_path)"
    grep -qF -- "A \`vpc-cni@<minor>\` or \`coredns@<minor>\` row is a single pin" "$(report_path)"
    local minor_findings
    minor_findings="$(findings_path)"
    [ "$(jq -r '.surfaces[] | select(.surface == "EKS Kubernetes Version") | .findings[0] | "\(.pin) \(.current) \(.standard_support_ends)"' "$minor_findings")" = "vpc-cni@1.36 v1.23.0-eksbuild.1 2026-09-15" ]
    [ "$(jq -r '.surfaces[] | select(.surface == "EKS Kubernetes Version") | .findings[1].pin' "$minor_findings")" = "coredns@1.36" ]

    # A refused read of that minor's builds is an incomplete lookup per
    # add-on, never a verdict on the pin.
    run_scan "$root" FAKE_HYPERPOD_AMI=trailing FAKE_ADDON_MINOR=fail
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: vpc-cni add-on lookup for EKS 1.36 (the newest minor HyperPod supports) failed or returned no versions."* ]]
    [[ "$output" == *"INCOMPLETE: coredns add-on lookup for EKS 1.36 (the newest minor HyperPod supports) failed or returned no versions."* ]]
    [[ "$output" != *"is not published for EKS"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"

    # HyperPod at (or ahead of) cdk.json's minor: the cluster runs cdk.json's
    # minor, whose pins the add-on check covers, so nothing is asked twice.
    # The call log is emptied first: the three scans above each asked twice.
    : > "$CALLS"
    run_scan "$root"
    [ "$status" -eq 0 ]
    [ "$(grep -c -- 'addonVersions\[\].addonVersion' "$CALLS")" = "0" ]

    # Two minors short, at a minor the tree pins no kube-proxy build for: the
    # EKS version section names the build to add and that minor's support
    # end, beside the lag row.
    run_scan "$root" FAKE_HYPERPOD_AMI=unpinned
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - kube-proxy@1.35: no pin for the newest minor HyperPod supports; add v1.35.0-eksbuild.1 to EKS_ADDON_KUBE_PROXY_BY_MINOR"* ]]
    [[ "$output" == *"HyperPod node AMIs stop at 1.35, cdk.json pins 1.37"* ]]
    [[ "$output" == *"EKS Kubernetes version:   1"* ]]
    grep -q -- '^aws eks describe-addon-versions --addon-name kube-proxy --kubernetes-version 1.35' "$CALLS"
    grep -qF -- "| \`kube-proxy@1.35\` | missing (the newest minor HyperPod supports) | v1.35.0-eksbuild.1 | 2026-05-15 |" "$(report_path)"
    grep -qF -- "A \`kube-proxy@<minor>\` row is an entry of \`EKS_ADDON_KUBE_PROXY_BY_MINOR\`" "$(report_path)"

    # An empty tree and a refused read are incomplete lookups, not verdicts.
    run_scan "$root" FAKE_HYPERPOD_AMI=empty
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: HyperPod node AMI lookup failed (ssm get-parameters-by-path /aws/service/sagemaker-hyperpod/ami/x86_64)."* ]]
    [[ "$output" != *"HyperPod node AMIs stop at"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
    run_scan "$root" FAKE_HYPERPOD_AMI=fail
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: HyperPod node AMI lookup failed (ssm get-parameters-by-path /aws/service/sagemaker-hyperpod/ami/x86_64)."* ]]
    # The AMI tree lists cdk.json's minor before CreateCluster accepts it (it
    # carried eks-1.37 while CreateCluster refused 1.37): the CreateCluster
    # pin caps the minor a HyperPod Region runs. Its add-on pins are checked
    # at that minor, and two consistency rows say which minor to run and that
    # the pin has a newer AMI to try.
    printf 'HYPERPOD_CREATE_CLUSTER_NEWEST_K8S = "1.36"\n' > "$root/cli/hyperpod_preflight.py"
    run_scan "$root"
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - HyperPod EKS minor vs cdk.json: HyperPod's CreateCluster accepts up to 1.36, cdk.json pins 1.37"* ]]
    [[ "$output" == *"  - HyperPod CreateCluster pin vs node AMIs: HyperPod node AMIs reach 1.37, HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is 1.36"* ]]
    [[ "$output" != *"HyperPod node AMIs stop at"* ]]
    [[ "$output" == *"EKS Kubernetes version:   0"* ]]
    [[ "$output" != *"INCOMPLETE:"* ]]
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    grep -q -- '^aws eks describe-addon-versions --addon-name vpc-cni --kubernetes-version 1.36 --query addons\[0\].addonVersions\[\].addonVersion' "$CALLS"
    grep -qF -- "| SageMaker HyperPod EKS minor (cdk.json / HyperPod CreateCluster) | HyperPod's CreateCluster accepts EKS up to 1.36 (HYPERPOD_CREATE_CLUSTER_NEWEST_K8S); cdk.json kubernetes_version is 1.37. A Region with HyperPod on runs 1.36 (gco release validate --kubernetes-version 1.36) |" "$(report_path)"
    grep -qF -- "| SageMaker HyperPod CreateCluster minor (cli/hyperpod_preflight.py / HyperPod node AMIs) | HyperPod node AMIs reach 1.37; HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is 1.36. Raise the pin on a branch and run gco release validate --kubernetes-version 1.37: the run creates a HyperPod cluster, which is the only test of what CreateCluster accepts |" "$(report_path)"
    [ "$(jq -r '.surfaces[] | select(.surface == "Version Consistency") | .count' "$(findings_path)")" = "2" ]
    # A pin the scan cannot read leaves the tree's minor in charge and the
    # scan incomplete.
    printf 'HYPERPOD_CREATE_CLUSTER_NEWEST_K8S = HYPERPOD_DEFAULT\n' > "$root/cli/hyperpod_preflight.py"
    run_scan "$root"
    [ "$status" -eq 0 ]
    [[ "$output" == *"INCOMPLETE: Could not read HYPERPOD_CREATE_CLUSTER_NEWEST_K8S from cli/hyperpod_preflight.py."* ]]
    [[ "$output" != *"HyperPod CreateCluster pin vs node AMIs"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
    printf 'HYPERPOD_CREATE_CLUSTER_NEWEST_K8S = "1.37"\n' > "$root/cli/hyperpod_preflight.py"

    # A pin for a minor EKS no longer keeps in standard support is a row to
    # retire; its build is looked up nowhere.
    "$REAL_PYTHON3" - "$root/gco/stacks/constants.py" <<'PY'
import sys
path = sys.argv[1]
with open(path) as f:
    text = f.read()
text = text.replace(
    '        "1.36": "v1.36.0-eksbuild.1",\n',
    '        "1.34": "v1.34.0-eksbuild.1",\n        "1.36": "v1.36.0-eksbuild.1",\n',
)
with open(path, "w") as f:
    f.write(text)
PY
    build_catalog "$root"
    run_scan "$root"
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - kube-proxy@1.34: v1.34.0-eksbuild.1 is pinned for a minor outside EKS standard support; retire the entry"* ]]
    [[ "$output" == *"EKS Kubernetes version:   1"* ]]
    [[ "$output" != *"INCOMPLETE:"* ]]
    [ "$(grep -c -- '--addon-name kube-proxy --kubernetes-version 1.34' "$CALLS")" = "0" ]
    grep -qF -- "| \`kube-proxy@1.34\` | v1.34.0-eksbuild.1 | retire (EKS 1.34 is out of standard support) | ended |" "$(report_path)"
}

@test "engine packages that went unhealthy are drift; companions the registry cannot answer for are a skip" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root" FAKE_ENGINE_PACKAGES=deprecated
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - @anthropic-ai/claude-code: deprecated"* ]]
    [[ "$output" == *"  - @openai/codex: deprecated"* ]]
    [[ "$output" == *"  - opencode-ai: deprecated"* ]]
    grep -qF -- "| @anthropic-ai/claude-code (CLAUDE_CODE_VERSION) | \`2.1.252\` | deprecated | [registry](https://www.npmjs.com/package/@anthropic-ai/claude-code) |" "$(report_path)"
    grep -qF -- "| opencode-ai (OPENCODE_VERSION) | \`1.18.31\` | deprecated | [registry](https://www.npmjs.com/package/opencode-ai) |" "$(report_path)"

    run_scan "$root" FAKE_COMPANIONS=unreachable
    [ "$status" -eq 0 ]
    [[ "$output" == *"Registry lookup failed for awslabs.aws-documentation-mcp-server (pypi); companion liveness incomplete."* ]]
    [[ "$output" == *"GCO autopilot pins:       (skipped)"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
    # A remote companion endpoint the network cannot reach is a skip too.
    run_scan "$root" FAKE_REMOTE_COMPANION=down
    [ "$status" -eq 0 ]
    [[ "$output" == *"Endpoint probe failed for https://mcp.example.test/mcp; companion liveness incomplete."* ]]
    [[ "$output" == *"GCO autopilot pins:       (skipped)"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
}

@test "kind-action steps and workflow python-version pins that disagree are consistency findings" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    cat >> "$root/.github/workflows/integration-tests.yml" <<'YAML'
  smoke:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@0000000000000000000000000000000000000000
        with:
          python-version: "3.13"
      - uses: helm/kind-action@0000000000000000000000000000000000000000
        with:
          version: "v0.32.0"
          node_image: "kindest/node:v1.35.0"
YAML
    build_catalog "$root"
    run_scan "$root"

    [ "$status" -eq 0 ]
    [[ "$output" == *"  - kind (across kind-action steps): v0.33.0 in .github/workflows/integration-tests.yml (job e2e); v0.32.0 in .github/workflows/integration-tests.yml (job smoke)"* ]]
    [[ "$output" == *"  - kind-node (across kind-action steps): kindest/node:v1.37.0@sha256:6666666666666666666666666666666666666666666666666666666666666666 in .github/workflows/integration-tests.yml (job e2e); kindest/node:v1.35.0 in .github/workflows/integration-tests.yml (job smoke)"* ]]
    [[ "$output" == *"  - kind node image (integration-tests.yml): kindest/node:v1.35.0 is not pinned by digest"* ]]
    [[ "$output" == *"  - python-version (CI vs runtime): 3.14 in .python-version, .github/workflows/integration-tests.yml python-version, .github/workflows/lint.yml python-version, gco/stacks/constants.py LAMBDA_PYTHON_RUNTIME; 3.13 in .github/workflows/integration-tests.yml python-version"* ]]
    grep -qF -- "| kind (across kind-action steps) | v0.33.0 in .github/workflows/integration-tests.yml (job e2e); v0.32.0 in .github/workflows/integration-tests.yml (job smoke) |" "$(report_path)"
    grep -qF -- "| python-version (CI vs runtime) | 3.14 in .python-version, .github/workflows/integration-tests.yml python-version, .github/workflows/lint.yml python-version, gco/stacks/constants.py LAMBDA_PYTHON_RUNTIME; 3.13 in .github/workflows/integration-tests.yml python-version |" "$(report_path)"
}

@test "a version-pin check that cannot run leaves the scan incomplete instead of clean" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    run_scan "$root" FAKE_VERSION_PINS=fail

    [ "$status" -eq 0 ]
    [[ "$output" == *"    Traceback (most recent call last): yaml not importable"* ]]
    [[ "$output" == *"INCOMPLETE: The version-pin consistency check (check_version_pins.py) failed; inspect its error above."* ]]
    [[ "$output" == *"Version consistency:      0"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
}

@test "the dashboard Region coordinate check reports a table entry the public list lacks, falls back when a Region's leaves cannot be read, and degrades by name on an empty list" {
    local root="$BATS_TEST_TMPDIR/checkout"
    make_consistent_checkout "$root"
    build_catalog "$root"
    # A code in REGION_COORDINATES that the public list does not carry is
    # drift in the other direction: a typo, or a Region that is gone.
    run_scan "$root" FAKE_REGION_LIST=stale
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - us-west-2: in REGION_COORDINATES but not in the public Region list"* ]]
    [[ "$output" == *"Dashboard Region coords:  1"* ]]
    grep -qF -- "| us-west-2 | not a public Region | not in /aws/service/global-infrastructure/regions | check the code for a typo; remove the entry if the Region is gone |" "$(report_path)"
    grep -qF -- '"surface": "Dashboard Region Coordinates"' "$(findings_path)"
    grep -qx 'scan_complete=true' "$GITHUB_OUTPUT"
    # A new Region whose leaves cannot be read is still reported, placed as
    # "unknown" rather than dropped or marked incomplete.
    run_scan "$root" FAKE_DRIFT=1 FAKE_REGION_DETAILS=fail FAKE_NETWORK=down FAKE_PIP=list-fails
    [ "$status" -eq 0 ]
    [[ "$output" == *"  - ap-southeast-7: public Region without coordinates on the dashboard map — unknown"* ]]
    grep -qF -- "| ap-southeast-7 | unknown | missing from REGION_COORDINATES |" "$(report_path)"
    # An empty public list is a lookup failure, not "every entry is stale".
    run_scan "$root" FAKE_REGION_LIST=empty
    [ "$status" -eq 0 ]
    [[ "$output" == *"Public Region list lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/global-infrastructure/regions)."* ]]
    [[ "$output" == *"Dashboard Region coords:  (skipped)"* ]]
    [[ "$output" != *"in REGION_COORDINATES but not in the public Region list"* ]]
    grep -qx 'scan_complete=false' "$GITHUB_OUTPUT"
}
