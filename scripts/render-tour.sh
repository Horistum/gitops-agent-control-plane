#!/usr/bin/env bash
# Rebuild the README replay from a successful offline tour. Requires ImageMagick 7.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
./scripts/agentctl tour > "$work/log"
mapfile -t output < "$work/log"

# Fail visibly if the tour layout changes. Never render paths from a live run.
if [[ ${output[3]} != '1/2  happy-path | '* || ${output[7]} != '     COMPLETED  '* ||
      ${output[9]} != '2/2  forbidden-path | '* || ${output[11]} != '     BLOCKED_POLICY  '* ||
      ${output[13]} != 'Both outcomes verified.'* ]]; then
    echo "Review the new tour transcript before rendering." >&2
    exit 1
fi

mono=DejaVu-Sans-Mono
command='./scripts/agentctl tour'
base=(-size 1060x460 xc:'#080f1f'
    -fill '#111d35' -draw 'rectangle 0,0 1059,72'
    -fill '#354866' -draw 'rectangle 0,72 1059,72'
    -font "${mono}-Bold" -pointsize 30 -fill '#8de3ff' -annotate +34+47 '$'
    -font "$mono" -pointsize 29 -fill '#f4f7ff')
frames=()
frame() {
    local file="$work/${#frames[@]}.png"
    local delay=$1
    shift
    magick "${base[@]}" "$@" -strip "$file"
    frames+=(-delay "$delay" "$file")
}

# Each reveal retains the previous output. Frame delays are in hundredths of a second.
for ((i=1; i<=${#command}; i++)); do
    frame 6 -annotate +72+47 "${command:0:i}" -fill '#8de3ff' \
        -draw "rectangle $((77+i*17)),22 $((89+i*17)),51"
done
base+=(-annotate +72+47 "$command"
    -fill '#8de3ff' -pointsize 21 -annotate +862+44 'OFFLINE TOUR'
    -fill '#354866' -draw 'rectangle 34,300 1026,300'
    -font "${mono}-Bold" -pointsize 26 -fill '#8de3ff' -annotate +34+121 '1/2'
    -fill '#f4f7ff' -annotate +110+121 "${output[3]#*| }")
frame 60
base+=(-font "$mono" -pointsize 25 -fill '#bdcbe0' -annotate +110+166 "${output[4]#     }")
frame 50
base+=(-fill '#91edd2' -annotate +110+214 "${output[5]#     }")
frame 50
base+=(-annotate +110+254 "${output[6]#     }")
frame 95
base+=(-fill '#10362f' -draw 'roundrectangle 850,88 1026,135 9,9'
    -font "${mono}-Bold" -pointsize 25 -fill '#91edd2' -annotate +870+121 'COMPLETED')
frame 150
base+=(-pointsize 26 -fill '#8de3ff' -annotate +34+352 '2/2'
    -fill '#f4f7ff' -annotate +110+352 "${output[9]#*| }")
frame 75
base+=(-font "$mono" -pointsize 25 -fill '#bdcbe0' -annotate +110+402 "${output[10]#     }")
frame 95
base+=(-fill '#3f2830' -draw 'roundrectangle 776,319 1026,366 9,9'
    -font "${mono}-Bold" -fill '#ffbba4' -annotate +796+352 'BLOCKED_POLICY')
frame 485

# Static viewers see the summary. Play the replay once, ending on the same frame.
magick -delay 140 "${frames[-1]}" "${frames[@]}" -loop 1 +dither -layers Optimize "$work/tour.gif"
mv "$work/tour.gif" docs/media/agentctl-tour.gif
