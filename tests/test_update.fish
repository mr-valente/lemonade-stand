#!/usr/bin/env fish
# An interactive fish config can define its own `path` helper, which shadows the
# `path` builtin. Drop it so the tests exercise the real code.
functions -e path

set -g tests_failed 0

function assert_equal --argument-names expected actual description
    if test "$expected" != "$actual"
        echo "FAIL: $description" >&2
        echo "  expected: $expected" >&2
        echo "  actual:   $actual" >&2
        set -g tests_failed (math $tests_failed + 1)
    end
end

function assert_output --argument-names want pattern description
    set -l found false
    string match -qr -- $pattern $argv[4..-1]; and set found true
    if test $found != $want
        echo "FAIL: $description" >&2
        printf '  output: %s\n' $argv[4..-1] >&2
        set -g tests_failed (math $tests_failed + 1)
    end
end

set -l repo (builtin path resolve (builtin path dirname (status filename))/..)
source "$repo/functions/update.fish"

# A Hugging Face cache holding one model, about to move from revision old to new.
set -g hub (mktemp -d)
set -g model_repo "$hub/models--org--Model"

function stage_update --argument-names leftover
    rm -rf -- $model_repo
    mkdir -p $model_repo/snapshots/old $model_repo/snapshots/new $model_repo/refs
    printf old-weights >$model_repo/snapshots/old/Model.gguf
    printf new-weights >$model_repo/snapshots/new/Model.gguf
    echo old >$model_repo/refs/main
    set -g leftover $leftover
    set -g pulled false
end

# Stand in for the server: one downloaded model, which resolves into the new
# revision once it has been pulled.
function __update_api --argument-names method url body timeout
    switch "$url"
        case /api/v1/health
            echo '{"status":"ok","all_models_loaded":[]}'
        case '/api/v1/models?show_all=true'
            echo '{"data":[{"id":"Model","recipe":"llamacpp","downloaded":true,"size":0}]}'
        case /api/v1/models/check-updates
            echo '{"models":["Model"]}'
        case '/api/v1/models/*/files?include_paths=true'
            set -l revision old
            test $pulled = true; and set revision new
            printf '{"files":[{"path":"%s","exists":true}]}\n' $model_repo/snapshots/$revision/Model.gguf
    end
end

# Like Lemonade since 2026.49, the pull moves refs/main and deletes the file it
# replaced, along with the old snapshot directory once that is empty.
function __update_pull
    set -g pulled true
    echo new >$model_repo/refs/main
    rm -- $model_repo/snapshots/old/Model.gguf
    if test -n "$leftover"
        printf %s $leftover >$model_repo/snapshots/old/README.md
    else
        rmdir $model_repo/snapshots/old
    end
end

stage_update ''
set -l output (update Model --yes 2>&1)
assert_equal 0 $status 'an update the server cleaned up after succeeds'
assert_output true '^Updated 1 model' 'the update is reported' $output
assert_output false 'Tip:|update --prune' 'nothing left behind means no prune tip' $output

stage_update 'left behind'
set -l output (update Model --yes 2>&1)
assert_equal 0 $status 'an update that left files behind succeeds'
assert_output true '^Tip: 11 B of the replaced revisions is still on disk\.$' 'the tip gives the size a prune would reclaim' $output
assert_output true "Run 'update --prune'" 'the tip names the command' $output
test -f $model_repo/snapshots/old/README.md
assert_equal 0 $status 'the tip deletes nothing'

stage_update 'left behind'
set -l output (update Model --yes --prune 2>&1)
assert_output false 'Tip:' 'an update with --prune prunes instead of giving the tip' $output
test -d $model_repo/snapshots/old
assert_equal 1 $status '--prune removes the rest of the old revision'

rm -rf -- "$hub"
test "$tests_failed" -eq 0; or exit 1
echo 'All update tests passed.'
