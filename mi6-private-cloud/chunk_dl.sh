#!/system/bin/sh
# 分块下载 Termux arm64 APK，规避大文件单连接掉线
URL="https://github.com/termux/termux-app/releases/download/v0.118.3/termux-app_v0.118.3%2Bgithub-debug_arm64-v8a.apk"
OUT=/data/local/tmp/Termux.apk
CHUNK=1048576          # 1MB/块
MINTOTAL=30000000      # 至少 30MB（Termux arm64 约 35MB），低于此视为中途掉线
TMP=/data/local/tmp/_chunk.bin
LOG=/data/local/tmp/_chunk.log
rm -f "$OUT"
i=0
while true; do
  start=$((i*CHUNK))
  end=$((start+CHUNK-1))
  ok=0
  for attempt in 1 2 3 4 5 6; do
    curl -sL -r ${start}-${end} --max-time 60 "$URL" -o "$TMP" -w "code=%{http_code} got=%{size_download}\n" > "$LOG" 2>/dev/null
    code=$(tail -1 "$LOG" | grep -o 'code=[0-9]*' | cut -d= -f2)
    got=$(tail -1 "$LOG" | grep -o 'got=[0-9]*' | cut -d= -f2)
    if [ "$code" = "206" ] && [ -n "$got" ] && [ "$got" = "$CHUNK" ]; then
      cat "$TMP" >> "$OUT"
      ok=1
      break
    elif [ "$code" = "206" ] && [ -n "$got" ] && [ "$got" -gt 0 ]; then
      # 可能是末块，也可能是中途掉线
      if [ $((start+got)) -ge $MINTOTAL ]; then
        cat "$TMP" >> "$OUT"
        ok=2
        break
      fi
      # 否则视为中途掉线，重试
    fi
    sleep 2
  done
  if [ "$ok" = "0" ]; then
    echo "CHUNK $i FAILED after retries"
    exit 1
  fi
  i=$((i+1))
  if [ "$ok" = "2" ]; then
    echo "EOF reached after $i chunks"
    break
  fi
done
echo "FINAL size=$(stat -c%s "$OUT")"
# 校验 ZIP/APK 头
head -c 2 "$OUT" | grep -q PK && echo "HEADER_OK(PK)" || echo "HEADER_BAD"
