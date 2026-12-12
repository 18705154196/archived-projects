#!/system/bin/sh
# 手机侧经 ghproxy.net 分块下载 Termux arm64（ghproxy 在服务器代取 GitHub，规避直连不稳）
BASE="https://ghproxy.net/https://github.com/termux/termux-app/releases/download/v0.118.3/termux-app_v0.118.3%2Bgithub-debug_arm64-v8a.apk"
OUT=/data/local/tmp/Termux.apk
CHUNK=1048576
TOTAL=35106607
TMP=/data/local/tmp/_chunk.bin
LOG=/data/local/tmp/_chunk.log
rm -f "$OUT"
nchunks=$(( (TOTAL + CHUNK - 1) / CHUNK ))
i=0
while [ $i -lt $nchunks ]; do
  start=$((i*CHUNK))
  end=$((start+CHUNK-1))
  if [ $end -ge $TOTAL ]; then end=$((TOTAL-1)); fi
  ok=0
  for attempt in 1 2 3 4 5 6; do
    curl -sL -r ${start}-${end} --max-time 90 "$BASE" -o "$TMP" -w "code=%{http_code} got=%{size_download}\n" > "$LOG" 2>/dev/null
    code=$(tail -1 "$LOG" | grep -o 'code=[0-9]*' | cut -d= -f2)
    got=$(tail -1 "$LOG" | grep -o 'got=[0-9]*' | cut -d= -f2)
    want=$((end-start+1))
    if [ "$code" = "206" ] && [ "$got" = "$want" ]; then
      cat "$TMP" >> "$OUT"
      ok=1
      break
    fi
    sleep 2
  done
  if [ "$ok" = "0" ]; then
    echo "CHUNK $i FAILED (want=$want code=$code got=$got)"
    exit 1
  fi
  i=$((i+1))
done
fs=$(stat -c%s "$OUT")
echo "DONE chunks=$nchunks final_size=$fs"
if [ "$fs" = "$TOTAL" ]; then echo "SIZE_OK"; else echo "SIZE_MISMATCH"; fi
head -c 2 "$OUT" | grep -q PK && echo "HEADER_OK(PK)" || echo "HEADER_BAD"
