package io.github.bobbyrc.beamos.tv;

import java.io.ByteArrayOutputStream;
import java.net.URLEncoder;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.LinkedHashMap;
import java.util.Map;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

/** The encodings of PROTOCOL.md. */
final class Wire {
    /** A message that is not valid. */
    static final class Invalid extends Exception {
        Invalid(String what) {
            super(what);
        }
    }

    /** What the TV sends back; proof is null for an answer without one. */
    static final class Answer {
        final int status;
        final byte[] body;
        final byte[] proof;

        Answer(int status, byte[] body, byte[] proof) {
            this.status = status;
            this.body = body;
            this.proof = proof;
        }

        Answer(int status, String... form) {
            this(status, form(form), null);
        }
    }

    private static final String BAD_IN_NAME = "\\x00-\\x1f\\x7f-\\x9f\\u202a-\\u202e\\u2066-\\u2069";
    private static final SecureRandom RANDOM = new SecureRandom();

    private Wire() {
    }

    static byte[] random(int size) {
        byte[] b = new byte[size];
        RANDOM.nextBytes(b);
        return b;
    }

    static int randomBelow(int bound) {
        return RANDOM.nextInt(bound);
    }

    static byte[] ascii(String text) {
        return text.getBytes(StandardCharsets.US_ASCII);
    }

    static byte[] utf8(String text) {
        return text.getBytes(StandardCharsets.UTF_8);
    }

    static byte[] join(byte[]... parts) {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        for (byte[] part : parts) out.write(part, 0, part.length);
        return out.toByteArray();
    }

    static byte[] fields(byte[]... parts) {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        for (byte[] part : parts) {
            out.write(ByteBuffer.allocate(4).putInt(part.length).array(), 0, 4);
            out.write(part, 0, part.length);
        }
        return out.toByteArray();
    }

    static byte[] mac(byte[] key, byte[] data) {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(key, "HmacSHA256"));
            return mac.doFinal(data);
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException(e);
        }
    }

    static byte[] sha256(byte[] data) {
        try {
            return MessageDigest.getInstance("SHA-256").digest(data);
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException(e);
        }
    }

    static String hex(byte[] data) {
        StringBuilder s = new StringBuilder();
        for (byte b : data) s.append(Character.forDigit(b >> 4 & 15, 16)).append(Character.forDigit(b & 15, 16));
        return s.toString();
    }

    static byte[] unhex(String text, int size) throws Invalid {
        if (text == null || !text.matches("[0-9a-f]{" + 2 * size + "}")) throw new Invalid("hex");
        byte[] b = new byte[size];
        for (int i = 0; i < size; i++) b[i] = (byte) Integer.parseInt(text.substring(2 * i, 2 * i + 2), 16);
        return b;
    }

    /** Names and values in turn. */
    static byte[] form(String... parts) {
        StringBuilder s = new StringBuilder();
        for (int i = 0; i < parts.length; i += 2) s.append(i == 0 ? "" : "&").append(encode(parts[i])).append('=').append(encode(parts[i + 1]));
        return ascii(s.toString());
    }

    private static String encode(String text) {
        try {
            return URLEncoder.encode(text, "UTF-8"); // the overload with a Charset is newer than the oldest Fire TVs
        } catch (java.io.UnsupportedEncodingException e) {
            throw new IllegalStateException(e);
        }
    }

    static Map<String, String> readForm(byte[] body) throws Invalid {
        Map<String, String> form = new LinkedHashMap<>();
        if (body.length == 0) return form;
        String[] pairs = new String(body, StandardCharsets.ISO_8859_1).split("&", -1);
        if (pairs.length > 16) throw new Invalid("too many fields");
        for (String pair : pairs) {
            String[] sides = pair.split("=", -1);
            if (sides.length != 2 || sides[0].isEmpty()) throw new Invalid("not a pair");
            if (form.put(decode(sides[0]), decode(sides[1])) != null) throw new Invalid("a field appears twice");
        }
        return form;
    }

    private static String decode(String text) throws Invalid {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (c == '%') {
                String digits = text.substring(i + 1, Math.min(i + 3, text.length()));
                if (!digits.matches("[0-9A-Fa-f]{2}")) throw new Invalid("percent");
                out.write(Integer.parseInt(digits, 16));
                i += 2;
            } else if (c == '+') {
                out.write(' ');
            } else if (c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || "*-._~".indexOf(c) >= 0) {
                out.write(c);
            } else {
                throw new Invalid("character");
            }
        }
        try {
            return StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(out.toByteArray())).toString();
        } catch (CharacterCodingException e) {
            throw new Invalid("UTF-8");
        }
    }

    static String readName(Map<String, String> form) throws Invalid {
        String name = form.get("name");
        if (name == null || name.isEmpty() || name.codePointCount(0, name.length()) > 40
                || !name.matches("[^" + BAD_IN_NAME + "]+")) throw new Invalid("name");
        return name;
    }

    /** A name that readName accepts, from what the owner of the TV typed. */
    static String cleanName(String text, String otherwise) {
        String name = text == null ? "" : text.replaceAll("[" + BAD_IN_NAME + "\\ud800-\\udfff&&[^\\x{10000}-\\x{10ffff}]]", "").trim();
        if (name.codePointCount(0, name.length()) > 40) name = name.substring(0, name.offsetByCodePoints(0, 40)).trim();
        return name.isEmpty() ? otherwise : name;
    }
}
