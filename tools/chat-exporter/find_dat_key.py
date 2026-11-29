#!/usr/bin/env python3
"""Unmask WeChat Linux ARM64 4.1.1.8 XOR-obfuscated V2 .dat & Emoticon AES keys from memory."""
import glob, json, os, re, sys
from Crypto.Cipher import AES

WECHAT_BIN = "/config/wechat/opt/wechat/wechat"
# Static XOR mask offsets verified on WeChat Linux ARM64 4.1.1.8:
# - V2 .dat AES key: 32 bytes (0x1006400 + 0x1004190)
# - Emoticon local cache AES-128-CBC key: 16 bytes (0x1006410)
DAT_MASK1_OFF = 0x1006400
DAT_MASK2_OFF = 0x1004190
EMO_MASK1_OFF = 0x1006410


def _is_valid_emoticon_plain(b: bytes) -> bool:
    return (
        b.startswith(b"\x89PNG\r\n\x1a\n")
        or b.startswith(b"\xff\xd8\xff")
        or b.startswith(b"GIF87a")
        or b.startswith(b"GIF89a")
        or (len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP")
        or b.startswith(b"wxgf")
    )


def _collect_emoticon_samples(wxid: str, limit: int = 5) -> list[tuple[str, bytes]]:
    base = f"/config/xwechat_files/{wxid}"
    globs = [
        f"{base}/business/emoticon/Thumb/**/*.thumb",
        f"{base}/business/emoticon/ThumbStore/**/*",
        f"{base}/business/emoticon/Persist/**/*",
        f"{base}/cache/*/Emoticon/**/*",
    ]
    samples: list[tuple[str, bytes]] = []
    for pattern in globs:
        for p in sorted(glob.glob(pattern, recursive=True), reverse=True):
            if not os.path.isfile(p):
                continue
            try:
                sz = os.path.getsize(p)
                if sz < 32 or sz % 16 != 0:
                    continue
                with open(p, "rb") as fp:
                    hdr = fp.read(32)
                if len(hdr) == 32 and not _is_valid_emoticon_plain(hdr):
                    samples.append((p, hdr))
                    if len(samples) >= limit:
                        return samples
            except OSError:
                continue
    return samples


def main():
    with open(WECHAT_BIN, "rb") as f:
        f.seek(DAT_MASK1_OFF); m1 = f.read(16)
        f.seek(DAT_MASK2_OFF); m2 = f.read(16)
        f.seek(EMO_MASK1_OFF); emo_mask = f.read(16)
    mask = m1 + m2

    pid = next(int(e) for e in os.listdir("/proc") if e.isdigit() and os.path.exists(f"/proc/{e}/comm") and open(f"/proc/{e}/comm").read().strip() == "wechat")
    keys_path = "/secrets/keys.json"
    with open(keys_path, "r", encoding="utf-8") as kf:
        keys = json.load(kf)
    wxid = keys["wxid"]
    xor_key = keys["dat_xor_key"]

    dat_paths = sorted(glob.glob(f"/config/xwechat_files/{wxid}/msg/attach/**/*_t.dat", recursive=True), reverse=True)
    samples = []
    for p in dat_paths:
        d = open(p, "rb").read()
        if len(d) >= 64 and d[:6] == b"\x07\x08\x56\x32\x08\x07" and (d[-2] ^ xor_key) == 0xFF and (d[-1] ^ xor_key) == 0xD9:
            samples.append((p, d))
            if len(samples) >= 5:
                break
    ct0 = samples[0][1][15:31] if samples else None

    emo_samples = _collect_emoticon_samples(wxid, limit=5)
    emo_ct0 = emo_samples[0][1][:16] if emo_samples else None

    hex_chars = set(b"0123456789abcdef")
    allowed = [bytes(sorted(c ^ mask[i] for c in hex_chars)) for i in range(32)]
    pat = re.compile(b"".join(b"[" + re.escape(a) + b"]" for a in allowed))

    found_dat = None
    found_emo = None
    with open(f"/proc/{pid}/maps") as mf, open(f"/proc/{pid}/mem", "rb", buffering=0) as mem:
        for line in mf:
            if (found_dat is not None or ct0 is None) and (found_emo is not None or emo_ct0 is None):
                break
            parts = line.split()
            if len(parts) < 2 or "r" not in parts[1] or "w" not in parts[1]:
                continue
            pname = parts[5] if len(parts) >= 6 else ""
            if pname.startswith("/dev/") or pname.startswith("/memfd:"):
                continue
            s, e = [int(x, 16) for x in parts[0].split("-")]
            if e - s > 512 * 1024 * 1024:
                continue
            try:
                mem.seek(s); buf = mem.read(e - s)
            except OSError:
                continue

            if found_dat is None and ct0 is not None:
                for m in pat.finditer(buf):
                    obf = m.group(0)
                    unmasked = bytes(obf[i] ^ mask[i] for i in range(32))
                    for cand, label in [(unmasked[:16], unmasked[:16].decode()), (bytes.fromhex(unmasked.decode()), "hex:" + unmasked.decode())]:
                        if AES.new(cand, AES.MODE_ECB).decrypt(ct0)[:3] == b"\xff\xd8\xff":
                            hits = sum(1 for _, d in samples if AES.new(cand, AES.MODE_ECB).decrypt(d[15:31])[:3] == b"\xff\xd8\xff")
                            if hits >= min(4, len(samples)):
                                found_dat = label
                                break
                    if found_dat:
                        break

            if found_emo is None and emo_ct0 is not None:
                # libc++ SSO std::string of length 16: byte[0] == 0x20, byte[1..16] == key ^ emo_mask, byte[17] == 0x00
                n = len(buf) - 24
                req_hits = min(3, len(emo_samples))
                for off in range(0, n, 8):
                    if buf[off] == 0x20 and buf[off + 17] == 0x00:
                        cand = bytes(buf[off + 1 + i] ^ emo_mask[i] for i in range(16))
                        plain0 = AES.new(cand, AES.MODE_CBC, iv=cand).decrypt(emo_ct0)
                        if _is_valid_emoticon_plain(plain0):
                            hits = sum(
                                1
                                for _, hdr in emo_samples
                                if _is_valid_emoticon_plain(AES.new(cand, AES.MODE_CBC, iv=cand).decrypt(hdr[:16]))
                            )
                            if hits >= req_hits:
                                found_emo = cand.hex()
                                break

    if not found_dat and not keys.get("dat_aes_key"):
        print("[-] V2 DAT AES key not found", file=sys.stderr)
        sys.exit(1)

    if found_dat:
        keys["dat_aes_key"] = found_dat
        print("[+] Verified and saved dat_aes_key to /secrets/keys.json")
    if found_emo:
        keys["emoticon_aes_key"] = found_emo
        print("[+] Verified and saved emoticon_aes_key to /secrets/keys.json")
    elif not emo_samples:
        print("[!] No local encrypted emoticon samples found yet; skipped emoticon_aes_key")
    else:
        print("[!] Warning: emoticon_aes_key not found in memory", file=sys.stderr)

    with open(keys_path, "w", encoding="utf-8") as kf:
        json.dump(keys, kf, ensure_ascii=False, indent=2)
    os.chmod(keys_path, 0o600)

if __name__ == "__main__":
    main()
