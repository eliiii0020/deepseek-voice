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

# 2. 自动在「应用程序」目录生成/更新带标准 macOS 比例图标的「DeepSeek Voice.app」原生应用包（不占桌面，固定在程序坞更清爽）
if [ -w "/Applications" ]; then
  APP_BUNDLE="/Applications/DeepSeek Voice.app"
else
  mkdir -p "$HOME/Applications"
  APP_BUNDLE="$HOME/Applications/DeepSeek Voice.app"
fi
LAUNCHER_BIN="$APP_BUNDLE/Contents/MacOS/launcher"
SOURCE_MARKER="$APP_BUNDLE/Contents/Resources/.source_dir"
ICON_VER_MARKER="$APP_BUNDLE/Contents/Resources/.icon_v3_embed"
NEED_REBUILD=0
if [ ! -d "$APP_BUNDLE" ] || [ ! -x "$LAUNCHER_BIN" ]; then
  NEED_REBUILD=1
elif [ ! -f "$SOURCE_MARKER" ] || [ "$(cat "$SOURCE_MARKER" 2>/dev/null)" != "$SCRIPT_DIR" ]; then
  NEED_REBUILD=1
elif [ ! -f "$ICON_VER_MARKER" ]; then
  NEED_REBUILD=1
elif command -v cc >/dev/null 2>&1 && head -c 2 "$LAUNCHER_BIN" 2>/dev/null | grep -q '^#!'; then
  NEED_REBUILD=1
fi

if [ "$NEED_REBUILD" -eq 1 ]; then
  echo "正在「应用程序」目录生成/更新 DeepSeek Voice.app..."
  rm -rf "$APP_BUNDLE"
  mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

  # 生成符合 macOS HIG 视觉留白比例（~82% 主体居中 + 1024@2x）的高清 AppIcon.icns
  ICONSET_DIR="$HOME/.deepseek_voice/AppIcon.iconset"
  rm -rf "$ICONSET_DIR" && mkdir -p "$ICONSET_DIR"
  LOGO_SRC="$SCRIPT_DIR/assets/logo.png"
  if [ -f "$LOGO_SRC" ] && command -v iconutil >/dev/null 2>&1; then
    "$PY_BIN" - "$LOGO_SRC" "$ICONSET_DIR" <<'PYEOF' || true
import os, sys
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter, QPixmap

src_path, out_dir = sys.argv[1], sys.argv[2]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
app = QGuiApplication([])
src = QPixmap(src_path)
if not src.isNull():
    base = QImage(1024, 1024, QImage.Format.Format_ARGB32_Premultiplied)
    base.fill(Qt.GlobalColor.transparent)
    p = QPainter(base)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    # macOS App Icon HIG 规范：主体约占 824/1024，四周留自然透明边距
    inner = 836
    offset = (1024 - inner) // 2
    scaled = src.scaled(inner, inner, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    p.drawPixmap(offset, offset, scaled)
    p.end()

    sizes = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
        ("icon_512x512@2x.png", 1024),
    ]
    for fname, px in sizes:
        img = base.scaled(px, px, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
        img.save(os.path.join(out_dir, fname), "PNG")
PYEOF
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
  <string>1.3</string>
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
  <key>NSAppleEventsUsageDescription</key>
  <string>用于自动学习你在输入框中修正的专有词条</string>
</dict>
</plist>
EOF

  # 优先编译「进程内直载 libpython」原生 Mach-O 启动器：
  # 绝不 execv 替换成外部 python3.12，确保运行进程的签名/BundleID/Info.plist 始终归属 com.eli.deepseekvoice，
  # 彻底解决 macOS 辅助功能与麦克风权限明明开了却判定未授权的问题！
  BUILT_NATIVE=0
  if command -v cc >/dev/null 2>&1; then
    LIBPY_PATH="$("$PY_BIN" -c '
import os, sys, sysconfig
ld = sysconfig.get_config_var("LDLIBRARY") or ""
candidates = [
    os.path.join(sys.base_prefix, "lib", ld),
    os.path.join(sys.base_prefix, ld),
    os.path.join(sysconfig.get_config_var("LIBDIR") or "", ld),
]
for c in candidates:
    if c and os.path.isfile(c) and c.endswith(".dylib"):
        print(os.path.realpath(c))
        break
' 2>/dev/null || true)"
    TMP_C="$HOME/.deepseek_voice/launcher_tmp.c"
    if [ -n "$LIBPY_PATH" ] && [ -f "$LIBPY_PATH" ]; then
      cat > "$TMP_C" <<EOF
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

typedef int (*py_bytes_main_fn)(int, char **);

int main(int argc, char *argv[]) {
    chdir("$SCRIPT_DIR");
    void *handle = dlopen("$LIBPY_PATH", RTLD_NOW | RTLD_GLOBAL);
    if (handle) {
        py_bytes_main_fn fn = (py_bytes_main_fn)dlsym(handle, "Py_BytesMain");
        if (fn) {
            char **new_argv = (char **)calloc((size_t)argc + 3, sizeof(char *));
            if (!new_argv) return 1;
            new_argv[0] = "$PY_BIN";
            new_argv[1] = "$SCRIPT_DIR/app.py";
            for (int i = 1; i < argc; i++) {
                new_argv[i + 1] = argv[i];
            }
            new_argv[argc + 1] = NULL;
            return fn(argc + 1, new_argv);
        }
    }
    char **fallback_argv = (char **)calloc((size_t)argc + 3, sizeof(char *));
    if (!fallback_argv) return 1;
    fallback_argv[0] = "$PY_BIN";
    fallback_argv[1] = "$SCRIPT_DIR/app.py";
    for (int i = 1; i < argc; i++) {
        fallback_argv[i + 1] = argv[i];
    }
    fallback_argv[argc + 1] = NULL;
    execv("$PY_BIN", fallback_argv);
    return 1;
}
EOF
    else
      cat > "$TMP_C" <<EOF
#include <stdlib.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    chdir("$SCRIPT_DIR");
    char **new_argv = (char **)calloc((size_t)argc + 3, sizeof(char *));
    if (!new_argv) return 1;
    new_argv[0] = "$PY_BIN";
    new_argv[1] = "$SCRIPT_DIR/app.py";
    for (int i = 1; i < argc; i++) {
        new_argv[i + 1] = argv[i];
    }
    new_argv[argc + 1] = NULL;
    execv("$PY_BIN", new_argv);
    return 1;
}
EOF
    fi
    if cc -O2 -o "$LAUNCHER_BIN" "$TMP_C" >/dev/null 2>&1; then
      BUILT_NATIVE=1
    fi
    rm -f "$TMP_C"
  fi

  if [ "$BUILT_NATIVE" -ne 1 ]; then
    cat > "$LAUNCHER_BIN" <<EOF
#!/bin/bash
cd "$SCRIPT_DIR"
exec "$PY_BIN" "$SCRIPT_DIR/app.py" "\$@"
EOF
  fi

  chmod +x "$LAUNCHER_BIN"
  printf '%s' "$SCRIPT_DIR" > "$SOURCE_MARKER"
  printf 'v3_embed' > "$ICON_VER_MARKER"
  if command -v codesign >/dev/null 2>&1; then
    codesign --force --deep --sign - --identifier com.eli.deepseekvoice "$APP_BUNDLE" >/dev/null 2>&1 || true
  fi
  echo "已在「应用程序」生成 DeepSeek Voice.app！"
fi

# 3. 优先通过 .app 包拉起，确保 macOS TCC 权限归属到 DeepSeek Voice.app
if [ -d "$APP_BUNDLE" ] && command -v open >/dev/null 2>&1; then
  open "$APP_BUNDLE"
else
  nohup "$PY_BIN" "$SCRIPT_DIR/app.py" >/dev/null 2>&1 &
fi
echo "DeepSeek Voice 已启动！"
