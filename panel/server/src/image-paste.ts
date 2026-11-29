export const MAX_PASTE_IMAGE_BYTES = 64 * 1024 * 1024;
// 大于约 1MB 的 PNG 会触发 xclip INCR 分段，旧版 KasmVNC（DLP_ClipTypes 含 image/png）抢读但不收完，
// 导致 xclip 死锁、应用卡住（上游 4436fe1 / 82f86d9）。未升级镜像的旧实例对超过此上限的 PNG 当场 413。
export const PASTE_IMAGE_PNG_MAX = 1_000_000;
export const PASTE_IMAGE_PNG_TOO_BIG =
  'PNG 图片超过 1MB：放进容器剪贴板会让应用卡死（KasmVNC 取剪贴板的缺陷）。请升级实例镜像或由面板压缩后重试，或改用「文件」发送';
export class PasteError extends Error {
  constructor(
    message: string,
    public statusCode = 400,
    public outcome: 'not-started' | 'unknown' = 'not-started',
    public code?: string,
  ) { super(message); }
}
export function validatePasteImage(mime: unknown, content: unknown): asserts content is Buffer {
  if (typeof mime !== 'string' || !Buffer.isBuffer(content) || !content.length) throw new PasteError('空图片或格式错误');
  if (content.length > MAX_PASTE_IMAGE_BYTES) throw new PasteError('图片超过 64 MiB', 413);
  const b = content;
  const valid = mime === 'image/png' ? b.length >= 24 && b.subarray(0, 8).equals(Buffer.from([137,80,78,71,13,10,26,10])) && b.toString('ascii',12,16)==='IHDR'
    : mime === 'image/jpeg' ? b.length >= 4 && b[0]===255 && b[1]===216 && b[2]===255
    : mime === 'image/gif' ? b.length >= 10 && /GIF8[79]a/.test(b.toString('ascii',0,6))
    : mime === 'image/webp' ? b.length >= 16 && b.toString('ascii',0,4)==='RIFF' && b.toString('ascii',8,12)==='WEBP'
    : mime === 'image/bmp' ? b.length >= 26 && b.toString('ascii',0,2)==='BM' : false;
  if (!valid) throw new PasteError('图片类型不支持或内容与 MIME 不符');
}
const active = new Set<string>();
export async function withInstanceInput<T>(id: string, operation: () => Promise<T>): Promise<T> {
  if (active.has(id)) throw new PasteError('该实例正在处理输入，请稍后再试', 409);
  active.add(id);
  try { return await operation(); } finally { active.delete(id); }
}
// Fixed program; MIME/path are positional arguments, never shell source.
// Compare the selection against this request before dispatching Ctrl+V. No Return.
export const IMAGE_PASTE_SCRIPT = `set -eu
display="\${DISPLAY:-}"
if [ -z "$display" ]; then for x in /tmp/.X11-unix/X*; do [ -e "$x" ] || continue; display=":\${x##*X}"; break; done; fi
export DISPLAY="\${display:-:1}"
command -v xclip >/dev/null
command -v xdotool >/dev/null
command -v timeout >/dev/null
trap 'rm -f -- "$2"; rmdir -- "\${2%/*}" 2>/dev/null || true' EXIT
# 清掉卡在 INCR 里未退出的历史 xclip 持有者，防止堆积并占着剪贴板（上游 4436fe1）
pkill -f '^xclip .*-i /tmp/woc-paste-' 2>/dev/null || true
timeout 5 xclip -selection clipboard -t "$1" -i "$2" >/dev/null 2>&1
ready=0
for i in {1..20}; do
  rc=0
  (set -o pipefail; timeout 2 xclip -selection clipboard -t "$1" -o 2>/dev/null | cmp -s -- "$2" -) || rc=$?
  if [ "$rc" = 0 ]; then ready=1; break; fi
  if [ "$rc" = 124 ]; then break; fi
  sleep 0.05
done
if [ "$ready" != 1 ]; then
  pkill -f '^xclip .*-i /tmp/woc-paste-' 2>/dev/null || true
  echo '容器剪贴板没有响应，已放弃这次粘贴（图片可能太大，请改用「文件」发送）' >&2
  exit 3
fi
rm -f -- "$2"
timeout 5 xdotool keyup --delay 0 Control_L Control_R Shift_L Shift_R Alt_L Alt_R Meta_L Meta_R Super_L Super_R ISO_Level3_Shift
timeout 5 xdotool key ctrl+v
`;
