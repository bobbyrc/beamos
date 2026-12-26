package io.github.bobbyrc.beamos.tv;

import static io.github.bobbyrc.beamos.tv.Wire.ascii;
import static io.github.bobbyrc.beamos.tv.Wire.fields;
import static io.github.bobbyrc.beamos.tv.Wire.join;
import static io.github.bobbyrc.beamos.tv.Wire.mac;
import static io.github.bobbyrc.beamos.tv.Wire.sha256;
import static io.github.bobbyrc.beamos.tv.Wire.utf8;

import java.math.BigInteger;
import java.security.GeneralSecurityException;
import java.security.KeyFactory;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.interfaces.ECPublicKey;
import java.security.spec.ECFieldFp;
import java.security.spec.ECGenParameterSpec;
import java.security.spec.ECParameterSpec;
import java.security.spec.ECPoint;
import java.security.spec.ECPublicKeySpec;
import java.util.Arrays;
import javax.crypto.KeyAgreement;
import javax.crypto.SecretKeyFactory;
import javax.crypto.spec.PBEKeySpec;

/** One pairing: the name of its Beamos, the keys, and the proofs made with them. */
final class Keys {
    final String name;
    final byte[] pairing;
    final byte[] order;
    final byte[] answer;

    Keys(String name, byte[] pairing, byte[] order, byte[] answer) {
        this.name = name;
        this.pairing = pairing;
        this.order = order;
        this.answer = answer;
    }

    byte[] orderProof(String method, String path, byte[] number, byte[] nonce, byte[] body) {
        return mac(order, fields(ascii("beamos-tv/1 order"), ascii(method), ascii(path), pairing, number, nonce, body));
    }

    byte[] answerProof(byte[] orderProof, int status, byte[] body) {
        return mac(answer, fields(ascii("beamos-tv/1 answer"), orderProof, ascii(Integer.toString(status)), body));
    }

    /** What a pairing gives: the proof that must come in finish, and the keys that are kept after it. */
    static final class Derived {
        final byte[] finish;
        final Keys keys;

        Derived(byte[] finish, Keys keys) {
            this.finish = finish;
            this.keys = keys;
        }
    }

    static byte[] transcript(byte[] beamosKey, String beamosName, byte[] tvKey, byte[] tv, byte[] attempt, String tvName) {
        return sha256(fields(ascii("beamos-tv/1 pairing"), beamosKey, utf8(beamosName), tvKey, tv, attempt, utf8(tvName)));
    }

    static Derived derive(byte[] secret, String code, byte[] transcript, String beamosName) {
        byte[] prk = mac(transcript, join(secret, slowHash(code, transcript)));
        Keys keys = new Keys(beamosName, Arrays.copyOf(key(prk, "pairing id"), 16), key(prk, "order"), key(prk, "answer"));
        return new Derived(mac(key(prk, "finish"), transcript), keys);
    }

    static byte[] slowHash(String code, byte[] salt) {
        try {
            return SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256").generateSecret(new PBEKeySpec(code.toCharArray(), salt, 200_000, 256)).getEncoded();
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException(e);
        }
    }

    private static byte[] key(byte[] prk, String label) {
        return mac(prk, join(ascii("beamos-tv/1 " + label), new byte[] {1}));
    }

    static KeyPair newKeyPair() {
        try {
            KeyPairGenerator g = KeyPairGenerator.getInstance("EC");
            g.initialize(new ECGenParameterSpec("secp256r1"));
            return g.generateKeyPair();
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException(e);
        }
    }

    static byte[] publicBytes(KeyPair pair) {
        ECPoint w = ((ECPublicKey) pair.getPublic()).getW();
        return join(new byte[] {4}, bytes32(w.getAffineX()), bytes32(w.getAffineY()));
    }

    private static byte[] bytes32(BigInteger n) {
        byte[] b = n.toByteArray(); // up to 33 bytes, with a sign
        byte[] out = new byte[32];
        int size = Math.min(b.length, 32);
        System.arraycopy(b, b.length - size, out, 32 - size, size);
        return out;
    }

    static byte[] sharedSecret(KeyPair own, byte[] other) throws Wire.Invalid {
        ECParameterSpec curve = ((ECPublicKey) own.getPublic()).getParams();
        if (other.length != 65 || other[0] != 4) throw new Wire.Invalid("point");
        BigInteger x = new BigInteger(1, Arrays.copyOfRange(other, 1, 33));
        BigInteger y = new BigInteger(1, Arrays.copyOfRange(other, 33, 65));
        // Checked here, because not every version of Android checks it.
        BigInteger p = ((ECFieldFp) curve.getCurve().getField()).getP();
        BigInteger right = x.pow(3).add(curve.getCurve().getA().multiply(x)).add(curve.getCurve().getB()).mod(p);
        if (x.compareTo(p) >= 0 || y.compareTo(p) >= 0 || !y.multiply(y).mod(p).equals(right)) throw new Wire.Invalid("point");
        try {
            KeyAgreement agreement = KeyAgreement.getInstance("ECDH");
            agreement.init(own.getPrivate());
            agreement.doPhase(KeyFactory.getInstance("EC").generatePublic(new ECPublicKeySpec(new ECPoint(x, y), curve)), true);
            return agreement.generateSecret();
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException(e);
        }
    }
}
