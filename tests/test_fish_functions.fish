# An interactive fish config can define its own `path` helper, which shadows the
# `path` builtin these functions rely on. Drop it so the tests exercise the real
# code rather than the surrounding shell.
functions -e path

set -g tests_failed 0

function assert_contains --argument-names expected description
    set -l values $argv[3..-1]
    if not contains -- "$expected" $values
        echo "FAIL: $description" >&2
        echo "  missing: $expected" >&2
        set -g tests_failed (math $tests_failed + 1)
    end
end

function assert_not_contains --argument-names unexpected description
    set -l values $argv[3..-1]
    if contains -- "$unexpected" $values
        echo "FAIL: $description" >&2
        echo "  unexpected: $unexpected" >&2
        set -g tests_failed (math $tests_failed + 1)
    end
end

function assert_equal --argument-names expected actual description
    if test "$expected" != "$actual"
        echo "FAIL: $description" >&2
        echo "  expected: $expected" >&2
        echo "  actual:   $actual" >&2
        set -g tests_failed (math $tests_failed + 1)
    end
end

function assert_path_missing --argument-names target description
    if test -e "$target"; or test -L "$target"
        echo "FAIL: $description" >&2
        echo "  still exists: $target" >&2
        set -g tests_failed (math $tests_failed + 1)
    end
end

function assert_path_exists --argument-names target description
    if not test -e "$target"; and not test -L "$target"
        echo "FAIL: $description" >&2
        echo "  missing: $target" >&2
        set -g tests_failed (math $tests_failed + 1)
    end
end

set -l repo_root (path resolve (path dirname (status filename))/..)
source "$repo_root/functions/pull.fish"

set -g pull_fixture '{
  "source":"huggingface",
  "recipe":"llamacpp",
  "repo_kind":"gguf",
  "suggested_name":"Qwen3.8-27B-GGUF",
  "suggested_labels":["chat","vision","mtp"],
  "mmproj_files":["mmproj-BF16.gguf","mmproj-F16.gguf"],
  "draft_files":["mtp-Qwen3.8-27B-Q4_0.gguf"],
  "variants":[{
    "name":"UD-Q4_K_XL",
    "primary_file":"Qwen3.8-27B-UD-Q4_K_XL.gguf",
    "files":["Qwen3.8-27B-UD-Q4_K_XL.gguf"],
    "draft_file":"MTP/mtp-Qwen3.8-27B-Q4_0.gguf",
    "size_bytes":17179869184
  }]
}'

function __pull_api
    echo $pull_fixture
end

function __pull_cli_exec
    set -g pull_cli_args $argv
end

function __pull_resolve_hf_companion --argument-names checkpoint filename
    echo $filename
end

# Exercise the command substitution used by interactive pulls. Menu output must
# remain visible on stderr without contaminating the selected checkpoint.
set -l menu_output (mktemp)
for answer in '' 1 ud-q4_k_xl
    set -l selected (printf '%s\n' "$answer" | __pull_prompt_variant "$pull_fixture" 2>$menu_output)
    assert_equal 0 $status 'variant prompt accepts default, index, and name'
    assert_equal 1 (count $selected) 'variant prompt emits exactly one value'
    assert_equal UD-Q4_K_XL "$selected" 'variant prompt returns only the canonical variant'
end
assert_contains 'Select a main GGUF variant:' 'variant menu is displayed on stderr' (cat $menu_output)
for answer in 0 2 unknown
    set -l selected (printf '%s\n' "$answer" | __pull_prompt_variant "$pull_fixture" 2>$menu_output)
    assert_equal 1 $status 'invalid variant selection fails'
    assert_equal 0 (count $selected) 'invalid variant selection emits no value'
end
set -l selected (__pull_prompt_variant "$pull_fixture" </dev/null 2>$menu_output)
assert_equal 1 $status 'EOF cancels variant selection'
assert_equal 0 (count $selected) 'cancelled selection emits no value'
rm -- $menu_output

# Simulate terminal input while keeping all server and download calls stubbed.
# The menus run inside command substitutions, which do not inherit a
# per-command stdin redirect, so feed each one explicitly.
set -l original_fixture $pull_fixture
set pull_fixture (printf '%s\n' "$pull_fixture" | jq -c '.draft_files += ["mtp-other-BF16.gguf"]')
function isatty
    return 0
end
functions -c __pull_prompt_variant __test_prompt_variant
function __pull_prompt_variant --argument-names variants
    printf '\n' | __test_prompt_variant "$variants"
end
functions -c __pull_prompt_draft __test_prompt_draft
function __pull_prompt_draft
    printf '%s\n' "$draft_answer" | __test_prompt_draft $argv
end
set -g draft_answer ''
set -g pull_cli_args
set -l prompt_input (mktemp)
printf '\n' >$prompt_input
pull unsloth/Qwen3.8-27B-GGUF <$prompt_input >/dev/null 2>/dev/null
assert_equal 0 $status 'interactive pull accepts default variant, draft, and model name'
assert_contains 'user.Qwen3.8-27B-GGUF-UD-Q4_K_XL' 'interactive default name contains only the variant' $pull_cli_args
assert_contains 'unsloth/Qwen3.8-27B-GGUF:UD-Q4_K_XL' 'interactive main checkpoint contains only the variant' $pull_cli_args
assert_contains 'unsloth/Qwen3.8-27B-GGUF:MTP/mtp-Qwen3.8-27B-Q4_0.gguf' \
    'the draft menu defaults to the draft recommended for the selected variant' $pull_cli_args

# An alternative companion advertised for other quants must be selectable, and
# a flattened choice must still reach the registration as a repository path.
set -g draft_answer 2
set -g pull_cli_args
pull unsloth/Qwen3.8-27B-GGUF <$prompt_input >/dev/null 2>/dev/null
assert_equal 0 $status 'interactive pull accepts an alternative draft'
assert_contains 'unsloth/Qwen3.8-27B-GGUF:mtp-other-BF16.gguf' \
    'the draft menu registers the alternative companion' $pull_cli_args
assert_not_contains 'unsloth/Qwen3.8-27B-GGUF:MTP/mtp-Qwen3.8-27B-Q4_0.gguf' \
    'choosing an alternative replaces the recommended draft' $pull_cli_args

# A cancelled draft menu must abort before anything is registered.
set -g draft_answer unknown
set -g pull_cli_args
pull unsloth/Qwen3.8-27B-GGUF <$prompt_input >/dev/null 2>/dev/null
assert_equal 1 $status 'an invalid draft selection fails the pull'
assert_equal '' "$pull_cli_args" 'an invalid draft selection never registers a model'

# --yes and --draft must keep their non-interactive contract.
set -g draft_answer 2
set -g pull_cli_args
pull --yes unsloth/Qwen3.8-27B-GGUF >/dev/null
assert_contains 'unsloth/Qwen3.8-27B-GGUF:MTP/mtp-Qwen3.8-27B-Q4_0.gguf' \
    '--yes takes the recommended draft without a menu' $pull_cli_args
set -g pull_cli_args
pull --draft mtp-other-BF16.gguf unsloth/Qwen3.8-27B-GGUF <$prompt_input >/dev/null 2>/dev/null
assert_contains 'unsloth/Qwen3.8-27B-GGUF:mtp-other-BF16.gguf' \
    '--draft bypasses the menu' $pull_cli_args
set -g pull_cli_args
pull --no-draft unsloth/Qwen3.8-27B-GGUF <$prompt_input >/dev/null 2>/dev/null
assert_not_contains draft '--no-draft skips the menu entirely' $pull_cli_args

rm -- $prompt_input
functions -e isatty __pull_prompt_variant __pull_prompt_draft
functions -c __test_prompt_variant __pull_prompt_variant
functions -c __test_prompt_draft __pull_prompt_draft
functions -e __test_prompt_variant __test_prompt_draft
set -e draft_answer
set pull_fixture $original_fixture

pull --yes --quant UD-Q4_K_XL unsloth/Qwen3.8-27B-GGUF >/dev/null
assert_contains 'unsloth/Qwen3.8-27B-GGUF:MTP/mtp-Qwen3.8-27B-Q4_0.gguf' \
    'pull preserves the repository-relative MTP path' $pull_cli_args
assert_contains draft 'pull registers the draft checkpoint role' $pull_cli_args
assert_contains mmproj 'pull registers the projector checkpoint role' $pull_cli_args
assert_contains mtp 'pull applies the MTP label' $pull_cli_args
assert_contains vision 'pull retains advertised labels' $pull_cli_args

set -g pull_cli_args
pull --yes --no-draft --no-mmproj unsloth/Qwen3.8-27B-GGUF >/dev/null
assert_not_contains draft '--no-draft omits the draft checkpoint role' $pull_cli_args
assert_not_contains mtp '--no-draft removes the companion-derived MTP label' $pull_cli_args
assert_not_contains mmproj '--no-mmproj omits the projector checkpoint role' $pull_cli_args
assert_not_contains vision '--no-mmproj removes the companion-derived vision label' $pull_cli_args

set -g pull_cli_args
pull --yes Qwen3-0.6B-GGUF >/dev/null
assert_equal 'pull Qwen3-0.6B-GGUF' (string join ' ' $pull_cli_args) \
    'registered models pass through without manual re-registration'

set -g pull_fixture '{
  "source":"huggingface",
  "recipe":"llamacpp",
  "repo_kind":"gguf",
  "suggested_name":"Legacy-GGUF",
  "suggested_labels":["chat"],
  "mmproj_files":[],
  "draft_files":["mtp-Legacy-Q4_0.gguf"],
  "variants":[{"name":"Q4_K_M","files":["Legacy-Q4_K_M.gguf"],"size_bytes":1}]
}'
function __pull_resolve_hf_companion
    echo 'MTP/mtp-Legacy-Q4_0.gguf'
end
set -g pull_cli_args
pull --yes legacy/Legacy-GGUF >/dev/null
assert_contains 'legacy/Legacy-GGUF:MTP/mtp-Legacy-Q4_0.gguf' \
    'pull repairs the flattened draft path from older servers' $pull_cli_args
assert_contains mtp 'legacy MTP discovery adds the missing label' $pull_cli_args

set -g repair_model_json '{
  "id":"user.Legacy-Q4",
  "checkpoint":"legacy/Legacy-GGUF:Q4_K_M",
  "checkpoints":{"main":"legacy/Legacy-GGUF:Q4_K_M"},
  "recipe":"llamacpp",
  "source":"huggingface",
  "registry_source":"huggingface",
  "labels":["chat"],
  "recipe_options":{"ctx_size":8192}
}'
set -g repaired_registration
function __pull_api --argument-names method path body timeout
    switch "$method $path"
        case 'GET /api/v1/models/user.Legacy-Q4'
            echo $repair_model_json
        case 'GET /api/v1/pull/variants?checkpoint=legacy/Legacy-GGUF&source=huggingface'
            echo $pull_fixture
        case 'POST /api/v1/models/register'
            set -g repaired_registration $body
            echo '{"status":"success"}'
        case '*'
            echo '{}'
    end
end
function __pull_refresh_registered
    if test "$repair_pull_fails" = true
        return 1
    end
    return 0
end
pull --yes --mtp Legacy-Q4 >/dev/null
set -l repaired_draft (printf '%s\n' "$repaired_registration" | jq -r '.checkpoints.draft')
assert_equal 'legacy/Legacy-GGUF:MTP/mtp-Legacy-Q4_0.gguf' $repaired_draft \
    '--mtp adds the discovered draft to the existing registration'
set -l repaired_ctx (printf '%s\n' "$repaired_registration" | jq -r '.recipe_options.ctx_size')
assert_equal 8192 $repaired_ctx \
    '--mtp preserves existing recipe options while adding the draft'

set -g repair_pull_fails true
pull --yes --mtp Legacy-Q4 >/dev/null 2>/dev/null
set -l repair_failure_status $status
assert_equal 1 $repair_failure_status \
    '--mtp reports a failed companion download'
set -l restored_draft (printf '%s\n' "$repaired_registration" | jq -r '.checkpoints.draft // empty')
assert_equal '' "$restored_draft" \
    '--mtp restores the original registration after a failed pull'
set -e repair_pull_fails

source "$repo_root/completions/pull.fish"
set -g pull_completion_fixture '{
  "variants":[{
    "name":"Q4_K_M",
    "size_bytes":1,
    "draft_file":"MTP/mtp-Legacy-Q4_0.gguf"
  }],
  "draft_files":["mtp-Legacy-Q4_0.gguf"],
  "mmproj_files":[]
}'
function __pull_completion_api
    echo $pull_completion_fixture
end

set -l quant_completion (complete -C 'pull legacy/Legacy-GGUF --quant ')
set -l quant_parts (string split \t -- $quant_completion[1])
assert_equal Q4_K_M $quant_parts[1] \
    'quant completion retains repository context after a value-taking option'

set -l draft_completion (complete -C 'pull unsloth/Qwen3.8-27B-GGUF --draft ')
set -l draft_parts (string split \t -- $draft_completion[1])
assert_equal 'MTP/mtp-Legacy-Q4_0.gguf' $draft_parts[1] \
    'draft completion prefers the preserved repository-relative path'

source "$repo_root/functions/update.fish"
function __update_cli
    echo lemonade
end
set -g pull_cli_args
__update_pull user.Legacy-Q4 >/dev/null
assert_equal 'pull user.Legacy-Q4' (string join ' ' $pull_cli_args) \
    'update re-pulls registered models through the enhanced pull function'

source "$repo_root/functions/delete.fish"
set -l sandbox (mktemp -d)
set -g delete_storage "$sandbox/hub"
set -g delete_repo "$delete_storage/models--unsloth--Model"
set -g delete_lock "$delete_storage/.locks/models--unsloth--Model"
mkdir -p "$delete_repo/snapshots/revision" "$delete_lock"
printf model >"$delete_repo/snapshots/revision/Model-Q4_K_M.gguf"
printf lock >"$delete_lock/download.lock"

set -g delete_before (printf '{"data":[{"id":"BuiltIn","source":"huggingface","registry_source":"huggingface","checkpoints":{"main":"unsloth/Model:Q4_K_M"},"recipe":"llamacpp","downloaded":true,"components":[]}]}')
# Built-in models remain in show_all after deletion with downloaded=false. The
# cleanup must exclude the model just deleted while still respecting other users.
set -g delete_after (printf '{"data":[{"id":"BuiltIn","source":"huggingface","registry_source":"huggingface","checkpoints":{"main":"unsloth/Model:Q4_K_M"},"recipe":"llamacpp","downloaded":false,"components":[]}]}')
set -g delete_inventory_calls 0

function __delete_inventory
    set -g delete_inventory_calls (math $delete_inventory_calls + 1)
    if test $delete_inventory_calls -eq 1
        echo $delete_before
    else
        echo $delete_after
    end
end

function __delete_api --argument-names method path body timeout
    switch $path
        case /api/v1/health
            echo '{"status":"ok"}'
        case '/api/v1/models/BuiltIn/files?include_paths=true'
            printf '{"files":[{"name":"Model-Q4_K_M.gguf","role":"main","path":"%s/snapshots/revision/Model-Q4_K_M.gguf","size_bytes":5,"exists":true}]}\n' $delete_repo
        case /api/v1/downloads
            echo '[]'
        case /api/v1/system-info
            printf '{"model_storage":{"path":"%s"}}\n' $delete_storage
        case /api/v1/delete
            echo '{"status":"success"}'
        case /internal/cleanup-cache
            echo '{"total_bytes":0,"orphaned_files":[]}'
        case '*'
            echo '{}'
    end
end

delete --yes BuiltIn >/dev/null
assert_path_missing "$delete_repo" 'delete removes an unshared repository cache'
assert_path_missing "$delete_lock" 'delete removes the matching Hugging Face lock directory'

set -l shared_repo "$delete_storage/models--unsloth--Shared"
set -l shared_snapshot "$shared_repo/snapshots/revision"
mkdir -p "$shared_snapshot"
set -l shard_one "$shared_snapshot/Shared-00001-of-00002.gguf"
set -l shard_two "$shared_snapshot/Shared-00002-of-00002.gguf"
printf one >"$shard_one"
printf two >"$shard_two"
set -l shared_record "user.Shared"\tmain\t"$shard_one"\t3

__delete_remove_shared_leftovers "$shared_record" --successful user.Shared --keep >/dev/null
assert_path_missing "$shard_one" 'shared-cache cleanup removes the resolved shard'
assert_path_missing "$shard_two" 'shared-cache cleanup removes every shard in the same family'

mkdir -p "$shared_snapshot"
printf one >"$shard_one"
printf two >"$shard_two"
__delete_remove_shared_leftovers "$shared_record" --successful user.Shared --keep "$shard_one" >/dev/null
assert_path_exists "$shard_one" 'shared-cache cleanup keeps a path claimed by another model'
assert_path_exists "$shard_two" 'keeping the primary shard keeps its entire shard family'

rm -rf -- "$sandbox"

# --- leftover cache directories -------------------------------------------

set -l cache_sandbox (mktemp -d)
set -g delete_storage "$cache_sandbox/hub"
set -g pinned_dir "$delete_storage/models--unsloth--Pinned"
set -g local_dir "$delete_storage/models--unsloth--Local"
set -g orphan_dir "$delete_storage/models--unsloth--Orphan"
set -g orphan_lock "$delete_storage/.locks/models--unsloth--Orphan"
set -g claimed_dir "$delete_storage/models--unsloth--Claimed"
set -g odd_dir "$delete_storage/models--unsloth--Odd--Name"

mkdir -p "$pinned_dir/snapshots/rev" "$local_dir/snapshots/rev" "$orphan_dir/snapshots/rev" \
    "$claimed_dir/snapshots/rev" "$odd_dir/snapshots/rev" "$orphan_lock"
printf pinned >"$pinned_dir/snapshots/rev/Pinned-Q4.gguf"
printf local >"$local_dir/snapshots/rev/Local-Q4.gguf"
printf orphan >"$orphan_dir/snapshots/rev/Orphan-Q4.gguf"
printf claimed >"$claimed_dir/snapshots/rev/Claimed-Q4.gguf"
printf odd >"$odd_dir/snapshots/rev/Odd-Q4.gguf"
printf lock >"$orphan_lock/download.lock"

# user.Pinned shares its repository with a built-in that is registered but holds
# nothing on disk. user.Local reports a local origin in `source`, so only
# `registry_source` identifies the registry that owns its directory, and it
# resolves no files, so the checkpoint is the only route to its directory.
set -g cache_models '[
  {"id":"user.Pinned","source":"huggingface","registry_source":"huggingface","checkpoints":{"main":"unsloth/Pinned:Pinned-Q4.gguf"},"recipe":"llamacpp","downloaded":true,"components":[]},
  {"id":"Pinned-GGUF","source":"huggingface","registry_source":"huggingface","checkpoints":{"main":"unsloth/Pinned:Pinned-Q4.gguf"},"recipe":"llamacpp","downloaded":false,"components":[]},
  {"id":"user.Local","source":"local_upload","registry_source":"huggingface","checkpoints":{"main":"unsloth/Local:Local-Q4.gguf"},"recipe":"llamacpp","downloaded":true,"components":[]},
  {"id":"user.Claimed","source":"huggingface","registry_source":"huggingface","checkpoints":{"main":"unsloth/Claimed:Claimed-Q4.gguf"},"recipe":"llamacpp","downloaded":true,"components":[]}
]'

function __cache_inventory --argument-names deleted
    printf '{"data":%s}\n' (printf '%s' $cache_models | jq -c --arg deleted "$deleted" \
        'map(select(.id != $deleted))')
end

# The first read is the inventory the delete is planned against; every later
# read is the inventory the server reports once the registration is gone.
set -g cache_deleted ''
set -g cache_reads 0
function __delete_inventory
    set -g cache_reads (math $cache_reads + 1)
    if test $cache_reads -eq 1
        __cache_inventory ''
    else
        __cache_inventory "$cache_deleted"
    end
end

function __delete_api --argument-names method path body timeout
    switch $path
        case /api/v1/health
            echo '{"status":"ok"}'
        case '/api/v1/models/user.Pinned/files?include_paths=true'
            printf '{"files":[{"name":"Pinned-Q4.gguf","role":"main","path":"%s/snapshots/rev/Pinned-Q4.gguf","size_bytes":6}]}\n' $pinned_dir
        case '/api/v1/models/user.Claimed/files?include_paths=true'
            printf '{"files":[{"name":"Claimed-Q4.gguf","role":"main","path":"%s/snapshots/rev/Claimed-Q4.gguf","size_bytes":7}]}\n' $claimed_dir
        case /api/v1/system-info
            printf '{"model_storage":{"path":"%s"}}\n' $delete_storage
        case /api/v1/downloads
            echo '[]'
        case /api/v1/delete
            echo '{"status":"success"}'
        case /internal/cleanup-cache
            echo '{"total_bytes":0,"orphaned_files":[]}'
        case '*'
            echo '{}'
    end
end

set cache_deleted user.Pinned
set cache_reads 0
delete --yes user.Pinned >/dev/null
assert_path_missing "$pinned_dir" \
    'a registration holding no files does not pin a repository directory'
assert_path_exists "$claimed_dir" \
    'a directory another downloaded model claims is left alone'

set cache_deleted user.Local
set cache_reads 0
delete --yes user.Local >/dev/null
assert_path_missing "$local_dir" \
    'the registry comes from registry_source when source carries a local origin'

set cache_deleted ''
set cache_reads 0

# A directory nothing claims is deletable by repository id, by directory name,
# and reports the lock directory with it.
delete --yes unsloth/Orphan >/dev/null
assert_path_missing "$orphan_dir" 'a leftover directory is deletable by repository id'
assert_path_missing "$orphan_lock" 'deleting a leftover directory takes its lock directory'

mkdir -p "$odd_dir/snapshots/rev"
delete --yes models--unsloth--Odd--Name >/dev/null
assert_path_missing "$odd_dir" 'a leftover directory is deletable by directory name'

delete --yes unsloth/Claimed >/dev/null 2>/dev/null
set -l claimed_status $status
assert_equal 1 $claimed_status 'deleting a claimed directory is refused'
assert_path_exists "$claimed_dir" 'a refused delete leaves the claimed directory in place'

delete --dry-run --yes unsloth/Claimed >/dev/null 2>/dev/null
mkdir -p "$orphan_dir/snapshots/rev"
printf orphan >"$orphan_dir/snapshots/rev/Orphan-Q4.gguf"
delete --dry-run unsloth/Orphan >/dev/null
assert_path_exists "$orphan_dir" 'a dry run leaves leftover directories in place'

# --- completions ----------------------------------------------------------

source "$repo_root/completions/delete.fish"

function __delete_completion_get --argument-names path
    switch $path
        case /internal/aliases
            echo '{"aliases":[]}'
        case '*'
            printf '{"data":%s}\n' $cache_models
    end
end

function __delete_completion_cache_dir
    echo $delete_storage
end

set -l offered
for line in (__delete_completion_targets)
    set -a offered (string split \t -- $line)[1]
end

assert_contains unsloth/Orphan 'completion offers a cache directory no model claims' $offered
assert_not_contains unsloth/Claimed \
    'completion leaves out a directory a downloaded model claims' $offered
assert_contains user.Claimed 'completion still offers registered models' $offered

mkdir -p "$delete_storage/models--unsloth--Odd--Name" "$delete_storage/datasets--foo--bar"
set offered
for line in (__delete_completion_targets)
    set -a offered (string split \t -- $line)[1]
end
assert_contains models--unsloth--Odd--Name \
    'a directory name that does not map back to a repository id is offered as itself' $offered
assert_not_contains datasets--foo--bar 'completion ignores non-model cache directories' $offered

rm -rf -- "$cache_sandbox"

# --- registry consistency --------------------------------------------------

set -l registry_sandbox (mktemp -d)
set -g registry_storage "$registry_sandbox/hub"
set -g aliased_dir "$registry_storage/models--unsloth--Aliased"
mkdir -p "$aliased_dir/snapshots/rev"
printf weights >"$aliased_dir/snapshots/rev/Aliased-Q4.gguf"

# user.Imported carries a local_path source: the server resolves it straight to
# the user's own file, so its own delete cannot find a models-- directory.
set -g registry_models '[
  {"id":"user.Aliased","source":"huggingface","registry_source":"huggingface","checkpoints":{"main":"unsloth/Aliased:Aliased-Q4.gguf"},"recipe":"llamacpp","downloaded":true,"components":[]},
  {"id":"user.Kept","source":"huggingface","registry_source":"huggingface","checkpoints":{"main":"unsloth/Kept:Kept-Q4.gguf"},"recipe":"llamacpp","downloaded":true,"components":[]},
  {"id":"user.Imported","source":"local_path","checkpoints":{"main":"/srv/models/imported.gguf"},"recipe":"llamacpp","downloaded":true,"components":[]}
]'
# `shorter` reaches user.Aliased only through `short`; `other` names a model
# that is not being deleted.
set -g registry_aliases '{"aliases":[{"alias":"short","target":"user.Aliased"},{"alias":"shorter","target":"short"},{"alias":"other","target":"user.Kept"}]}'
set -g registry_deleted ''
set -g registry_stale false
set -g alias_missing false
set -g alias_deletes
set -g registry_reads 0

function __delete_inventory
    set -g registry_reads (math $registry_reads + 1)
    if test $registry_reads -eq 1; or test "$registry_stale" = true
        printf '{"data":%s}\n' $registry_models
    else
        printf '{"data":%s}\n' (printf '%s' $registry_models | jq -c \
            --arg deleted "$registry_deleted" 'map(select(.id != $deleted))')
    end
end

function __delete_api --argument-names method path body timeout
    switch "$method $path"
        case 'GET /api/v1/health'
            echo '{"status":"ok"}'
        case 'GET /internal/aliases'
            echo $registry_aliases
        case 'GET /api/v1/models/user.Aliased/files?include_paths=true'
            printf '{"files":[{"name":"Aliased-Q4.gguf","role":"main","path":"%s/snapshots/rev/Aliased-Q4.gguf","size_bytes":7}]}\n' $aliased_dir
        case 'GET /api/v1/system-info'
            printf '{"model_storage":{"path":"%s"}}\n' $registry_storage
        case 'GET /api/v1/downloads'
            echo '[]'
        case 'POST /api/v1/delete'
            echo '{"status":"success"}'
        case 'DELETE /internal/aliases/*'
            set -ga alias_deletes (string replace 'DELETE /internal/aliases/' '' -- "$method $path")
            if test "$alias_missing" = true
                echo '{"error":{"message":"Alias not found: short"}}'
                return 1
            end
            echo '{"status":"deleted"}'
        case 'POST /internal/cleanup-cache'
            echo '{"total_bytes":0,"orphaned_files":[]}'
        case '*'
            echo '{}'
    end
end

set registry_deleted user.Aliased
delete --yes user.Aliased >/dev/null 2>"$registry_sandbox/error"
set -l aliased_status $status
assert_equal 0 $aliased_status 'a confirmed delete succeeds'
set -l removed_alias_names (string join ' ' $alias_deletes)
assert_equal 'short shorter' "$removed_alias_names" \
    'deleting a model removes every alias that resolves to it, chained ones included'
assert_not_contains other 'an alias for a model that stays is left alone' $alias_deletes
assert_path_missing "$aliased_dir" 'the deleted model still loses its repository cache'

# A 404 from the alias endpoint means the name is already gone, not a failure.
set alias_missing true
set alias_deletes
set registry_reads 0
delete --yes user.Aliased >/dev/null 2>"$registry_sandbox/error"
set -l missing_status $status
assert_equal 0 $missing_status 'an alias the server no longer holds does not fail the delete'
set alias_missing false

set alias_deletes
set registry_reads 0
delete --yes user.Imported >/dev/null 2>"$registry_sandbox/error"
set -l imported_status $status
assert_equal 1 $imported_status 'a local_path model is refused before the server can fail on it'
set -l imported_error (string join ' ' (cat "$registry_sandbox/error"))
set -l names_file no
string match -q '*/srv/models/imported.gguf*' -- "$imported_error"; and set names_file yes
assert_equal yes $names_file 'refusing a local_path model names the file it leaves alone'
assert_equal 0 (count $alias_deletes) 'a refused local_path delete touches no aliases'

# The server answering "success" is not proof: the registry is read back.
set registry_stale true
set alias_deletes
set registry_reads 0
delete --yes user.Kept >/dev/null 2>"$registry_sandbox/error"
set -l stale_status $status
assert_equal 1 $stale_status 'a model the server still reports as downloaded fails the delete'
set -l stale_error (string join ' ' (cat "$registry_sandbox/error"))
set -l warned no
string match -q '*still reports*' -- "$stale_error"; and set warned yes
assert_equal yes $warned 'an unconfirmed deletion is reported rather than passing silently'
set registry_stale false

rm -rf -- "$registry_sandbox"

# --- 2026.49 naming --------------------------------------------------------

# Since 2026.49 the inventory lists a registration under its bare name with a
# "custom" label, while aliases.json keeps the `user.` prefix.
set -l bare_sandbox (mktemp -d)
set -g bare_storage "$bare_sandbox/hub"
set -g bare_dir "$bare_storage/models--unsloth--Gemma"
set -g bare_models '[
  {"id":"Gemma","labels":["custom","chat"],"source":"huggingface","registry_source":"huggingface","checkpoints":{"main":"unsloth/Gemma:Gemma-Q4.gguf"},"recipe":"llamacpp","downloaded":true,"components":[]},
  {"id":"Builtin-GGUF","labels":["chat"],"source":"huggingface","registry_source":"huggingface","checkpoints":{"main":"unsloth/Builtin:Builtin-Q4.gguf"},"recipe":"llamacpp","downloaded":true,"components":[]}
]'
set -g bare_aliases '{"aliases":[{"alias":"lime","target":"user.Gemma"},{"alias":"keep","target":"Builtin-GGUF"}]}'
set -g bare_reads 0
set -g bare_deleted
set -g alias_deletes

function __delete_inventory
    set -g bare_reads (math $bare_reads + 1)
    if test $bare_reads -eq 1
        printf '{"data":%s}\n' $bare_models
    else
        printf '{"data":%s}\n' (printf '%s' $bare_models | jq -c 'map(select(.id != "Gemma"))')
    end
end

function __delete_api --argument-names method path body timeout
    switch "$method $path"
        case 'GET /api/v1/health'
            echo '{"status":"ok"}'
        case 'GET /internal/aliases'
            echo $bare_aliases
        case 'GET /api/v1/models/Gemma/files?include_paths=true'
            printf '{"files":[{"name":"Gemma-Q4.gguf","role":"main","path":"%s/snapshots/rev/Gemma-Q4.gguf","size_bytes":6}]}\n' $bare_dir
        case 'GET /api/v1/system-info'
            printf '{"model_storage":{"path":"%s"}}\n' $bare_storage
        case 'GET /api/v1/downloads'
            echo '[]'
        case 'POST /api/v1/delete'
            set -ga bare_deleted (printf '%s\n' "$body" | jq -r '.model_name')
            echo '{"status":"success"}'
        case 'DELETE /internal/aliases/*'
            set -ga alias_deletes (string replace 'DELETE /internal/aliases/' '' -- "$method $path")
            echo '{"status":"deleted"}'
        case 'POST /internal/cleanup-cache'
            echo '{"total_bytes":0,"orphaned_files":[]}'
        case '*'
            echo '{}'
    end
end

function bare_delete
    mkdir -p "$bare_dir/snapshots/rev"
    printf gemma >"$bare_dir/snapshots/rev/Gemma-Q4.gguf"
    set -g bare_reads 0
    set -g bare_deleted
    set -g alias_deletes
    delete --yes $argv >/dev/null 2>"$bare_sandbox/error"
end

bare_delete user.Gemma
assert_equal 0 $status 'user.<name> deletes a registration listed under its bare name'
assert_equal Gemma "$bare_deleted" 'the delete is sent for the name the server lists'
assert_equal lime "$alias_deletes" 'an alias whose target keeps the user. prefix goes with the model'
assert_path_missing "$bare_dir" 'the registration still loses its repository cache'

bare_delete Gemma
assert_equal 0 $status 'the bare name deletes the registration too'
assert_equal lime "$alias_deletes" 'deleting by bare name removes an alias that targets user.<name>'

bare_delete user.Gemma Gemma
assert_equal Gemma "$bare_deleted" 'one model named both ways is deleted once'

bare_delete user.Builtin-GGUF
assert_equal 1 $status 'user.<name> never resolves to a built-in of that name'
assert_equal '' "$bare_deleted" 'a built-in is not deleted under a user. name'

rm -rf -- "$bare_sandbox"

fish --no-config "$repo_root/tests/test_mtp.fish"
or set -g tests_failed (math $tests_failed + 1)
fish --no-config "$repo_root/tests/test_flm_functions.fish"
or set -g tests_failed (math $tests_failed + 1)
fish --no-config "$repo_root/tests/test_backend_path.fish"
or set -g tests_failed (math $tests_failed + 1)
fish --no-config "$repo_root/tests/test_versions.fish"
or set -g tests_failed (math $tests_failed + 1)
fish --no-config "$repo_root/tests/test_list.fish"
or set -g tests_failed (math $tests_failed + 1)

if test $tests_failed -gt 0
    echo "$tests_failed test(s) failed." >&2
    exit 1
end

echo 'All Fish function tests passed.'
