#!/usr/bin/env bash
# Maintainer-only renderer. Run the offline pilot, then typeset its verified results
# with ImageMagick 7 and DejaVu Sans Mono. Short Git IDs vary between runs.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
./scripts/agentctl pilot > "$work/log"
mapfile -t lines < "$work/log"

# Keep the summary tied to the actual pilot. Never render raw provider output.
merged='^     COMPLETED  Candidate ([0-9a-f]{10}) -> verified merge ([0-9a-f]{10})$'
blocked='^     No partial fix, no merge\. Local main stays at ([0-9a-f]{10})\.$'
changed() { echo 'Review the new pilot transcript before rendering.' >&2; exit 1; }
[[ ${#lines[@]} == 13 && ${lines[0]} == *'Recorded AI proposals' &&
   ${lines[1]} == 'Execution: trusted local example | Local Git only' &&
   ${lines[3]} == '1/2  Preview requests 0 replicas. Original CLI prints 1.' &&
   ${lines[4]} == '     -    return count or 1' && ${lines[5]} == '     +    return count' &&
   ${lines[6]} == '     ReplicaCount:test_explicit_zero  FAIL on original, PASS on candidate' &&
   ${lines[8]} == '     Merged CLI prints 0. Omitted = 1. Production = 3.' &&
   ${lines[10]} == '2/2  Same fix plus a deliberate edit to deploy/production.json' &&
   ${lines[11]} == '     BLOCKED_POLICY  Edit exceeds path authority: deploy/production.json' &&
   ${lines[7]} =~ $merged ]] || changed
candidate=${BASH_REMATCH[1]} merge=${BASH_REMATCH[2]}
[[ ${lines[12]} =~ $blocked ]] || changed
base=${BASH_REMATCH[1]}

mono=DejaVu-Sans-Mono
cmd='./scripts/agentctl pilot'
cyan='#8de3ff' ink='#f4f7ff' muted='#bdcbe0' green='#91edd2' red='#ffbba4'
scene=(-size 1060x600 xc:'#080f1f'
    -fill '#111d35' -draw 'rectangle 0,0 1059,111'
    -fill '#354866' -draw 'rectangle 0,111 1059,111'
    -font "${mono}-Bold" -pointsize 30 -fill "$cyan" -annotate +34+48 '$'
    -pointsize 22 -annotate +850+45 'SCALE TO ZERO'
    -font "$mono" -pointsize 23 -fill "$muted"
    -annotate +34+89 'Recorded AI responses, reviewed in advance  •  Real local Git'
    -pointsize 29 -fill "$ink")
frames=()
frame() {
    local image="$work/${#frames[@]}.png" delay=$1
    shift
    magick "${scene[@]}" "$@" -strip "$image"
    frames+=(-delay "$delay" "$image")
}

# Reveal the diff, the same test on both revisions, then the second proposal.
for ((i=1; i<=${#cmd}; i++)); do
    frame 5 -annotate +72+48 "${cmd:0:i}" -fill "$cyan" \
        -draw "rectangle $((77+i*17)),22 $((89+i*17)),52"
done
scene+=(-annotate +72+48 "$cmd" -font "${mono}-Bold" -pointsize 27
    -fill "$cyan" -annotate +34+166 '1/2'
    -fill "$ink" -annotate +108+166 'Preview requests 0 replicas')
frame 68
scene+=(-font "$mono" -pointsize 26 -fill "$red" -annotate +108+222 "- ${lines[4]:10}")
frame 40
scene+=(-fill "$green" -annotate +570+222 "+ ${lines[5]:10}")
frame 55
scene+=(-fill "$muted" -annotate +108+274 'test_explicit_zero'
    -fill "$red" -annotate +458+274 'FAIL original')
frame 70
scene+=(-fill "$green" -annotate +776+274 'PASS candidate')
frame 75
scene+=(-fill "$muted" -annotate +108+326 "Candidate $candidate"
    -fill "$cyan" -annotate +458+326 '→'
    -fill "$ink" -annotate +528+326 "Verified merge $merge")
frame 75
scene+=(-fill '#101f34' -draw 'roundrectangle 108,352 1026,410 8,8'
    -font "${mono}-Bold" -pointsize 25 -fill "$green" -annotate +125+390 'CLI  1 → 0'
    -font "$mono" -fill "$muted" -annotate +359+390 'Default 1'
    -fill "$ink" -annotate +626+390 'Production stays at 3'
    -fill '#10362f' -draw 'roundrectangle 850,133 1026,180 9,9'
    -font "${mono}-Bold" -fill "$green" -annotate +870+166 'COMPLETED')
frame 120
scene+=(-fill '#354866' -draw 'rectangle 34,437 1026,437'
    -pointsize 27 -fill "$cyan" -annotate +34+485 '2/2'
    -fill "$ink" -annotate +108+485 'Same fix plus a deliberate edit')
frame 62
scene+=(-font "$mono" -pointsize 26 -fill "$red" -annotate +108+531 "${lines[10]##* }")
frame 60
scene+=(-fill "$muted" -annotate +108+576 "No commit or merge. Local main stays at $base."
    -fill '#3f2830' -draw 'roundrectangle 776,452 1026,499 9,9'
    -font "${mono}-Bold" -pointsize 25 -fill "$red" -annotate +796+485 'BLOCKED_POLICY')
frame 325

# Static readers see the complete summary. Play once and hold on the same frame.
magick -delay 130 "${frames[-1]}" "${frames[@]}" -loop 1 +dither -layers Optimize "$work/pilot.gif"
mv "$work/pilot.gif" docs/media/scale-to-zero.gif
