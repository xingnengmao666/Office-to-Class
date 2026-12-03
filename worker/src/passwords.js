const encoder = new TextEncoder();
const FORMAT = "pbkdf2-sha256-v1";
const ITERATIONS = 12000;
const SALT = /^[a-f0-9]{32}$/;
const VERIFIER = /^[a-f0-9]{64}$/;

export function validPassword(value, minimum = 8) {
  if (typeof value !== "string" || value.length > 256
      || /[\u0000-\u001f\u007f-\u009f\ud800-\udfff]/u.test(value)) return false;
  const length = Array.from(value).length;
  return length >= minimum && length <= 128 && value.trim() !== "";
}

function hex(bytes) {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function derive(password, salt, secret) {
  if (!VERIFIER.test(secret ?? "")) throw new Error("Password secret is unavailable");
  const pepper = await crypto.subtle.importKey(
    "raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const hardened = await crypto.subtle.sign("HMAC", pepper, encoder.encode(password));
  const key = await crypto.subtle.importKey("raw", hardened, "PBKDF2", false, ["deriveBits"]);
  const bytes = await crypto.subtle.deriveBits({
    name: "PBKDF2", hash: "SHA-256", salt: encoder.encode(salt), iterations: ITERATIONS,
  }, key, 256);
  return hex(new Uint8Array(bytes));
}

export async function createPasswordDigest(password, secret) {
  const salt = hex(crypto.getRandomValues(new Uint8Array(16)));
  return [FORMAT, salt, await derive(password, salt, secret)].join("$");
}

export async function matchPassword(password, stored, secret) {
  if (VERIFIER.test(stored ?? "")) {
    // Existing accounts use SHA-256 with a uniformly random 192-bit password.
    const bytes = await crypto.subtle.digest("SHA-256", encoder.encode(password));
    return crypto.subtle.timingSafeEqual(
      encoder.encode(hex(new Uint8Array(bytes))), encoder.encode(stored),
    );
  }
  const [format, salt, verifier] = (stored ?? "").split("$");
  const validDigest = format === FORMAT && SALT.test(salt) && VERIFIER.test(verifier);
  const actual = await derive(password, validDigest ? salt : "0".repeat(32), secret);
  return validDigest && crypto.subtle.timingSafeEqual(encoder.encode(actual), encoder.encode(verifier));
}
