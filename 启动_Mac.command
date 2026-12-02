#!/bin/bash
set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_DIR="$HOME/.deepseek_voice/venv"
PY_BIN="$VENV_DIR/bin/python3"

mkdir -p "$HOME/.deepseek_voice"

# 1. 自动准备独立虚拟环境（避开 macOS 系统 Python PEP-668 限制，且不污染仓库）
if [ ! -x "$PY_BIN" ]; then
  echo "首次运行：正在创建 Mac 独立运行环境..."
  python3 -m venv "$VENV_DIR"
fi

if ! "$PY_BIN" -c "import PySide6, sounddevice, pynput, requests" 2>/dev/null; then
  echo "正在安装轻量依赖（PySide6 / sounddevice / pynput / requests）..."
  "$PY_BIN" -m pip install --upgrade pip -q
  "$PY_BIN" -m pip install -r "$SCRIPT_DIR/requirements.txt"
fi

# 2. 首次自动在 Mac 桌面生成带专属图标的「DeepSeek Voice.app」应用包（无黑框启动）
APP_BUNDLE="$HOME/Desktop/DeepSeek Voice.app"
if [ ! -d "$APP_BUNDLE" ]; then
  echo "正在桌面生成 DeepSeek Voice.app 专属图标应用..."
  mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

  # 利用 macOS 原生 sips + iconutil 将 logo.png 转为高清 AppIcon.icns
  ICONSET_DIR="$HOME/.deepseek_voice/AppIcon.iconset"
  rm -rf "$ICONSET_DIR" && mkdir -p "$ICONSET_DIR"
  LOGO_SRC="$SCRIPT_DIR/assets/logo.png"
  if [ -f "$LOGO_SRC" ] && command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
    for sz in 16 32 128 256 512; do
      sips -z $sz $sz "$LOGO_SRC" --out "$ICONSET_DIR/icon_${sz}x${sz}.png" >/dev/null 2>&1 || true
      sz2=$((sz * 2))
      if [ $sz2 -le 512 ]; then
        sips -z $sz2 $sz2 "$LOGO_SRC" --out "$ICONSET_DIR/icon_${sz}x${sz}@2x.png" >/dev/null 2>&1 || true
      fi
    done
    cp "$LOGO_SRC" "$ICONSET_DIR/icon_256x256@2x.png" 2>/dev/null || true
    iconutil -c icns "$ICONSET_DIR" -o "$APP_BUNDLE/Contents/Resources/AppIcon.icns" >/dev/null 2>&1 || true
    rm -rf "$ICONSET_DIR"
  fi

  cat > "$APP_BUNDLE/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>DeepSeek Voice</string>
  <key>CFBundleDisplayName</key>
  <string>DeepSeek Voice</string>
  <key>CFBundleIdentifier</key>
  <string>com.eli.deepseekvoice</string>
  <key>CFBundleVersion</key>
  <string>1.0</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleExecutable</key>
  <string>launcher</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSMicrophoneUsageDescription</key>
  <string>用于录制语音并交由 DeepSeek 转写整理</string>
</dict>
</plist>
EOF

  cat > "$APP_BUNDLE/Contents/MacOS/launcher" <<EOF
#!/bin/bash
cd "$SCRIPT_DIR"
exec "$PY_BIN" "$SCRIPT_DIR/app.py"
EOF
  chmod +x "$APP_BUNDLE/Contents/MacOS/launcher"
  echo "已在 Mac 桌面生成「DeepSeek Voice.app」，以后直接双击桌面图标即可！"
fi

# 3. 后台无终端框拉起应用
nohup "$PY_BIN" "$SCRIPT_DIR/app.py" >/dev/null 2>&1 &
echo "DeepSeek Voice 已启动！"
