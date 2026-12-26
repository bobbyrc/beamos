package io.github.bobbyrc.beamos.tv;

import io.github.bobbyrc.beamos.tv.Wire.Answer;
import io.github.bobbyrc.beamos.tv.Wire.Invalid;
import java.security.KeyPair;
import java.security.MessageDigest;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.locks.ReentrantLock;
import java.util.function.LongSupplier;

/** The code on the screen and the attempts to pair with it. It stores nothing: Orders saves a pairing at its first proved order. */
final class Pairing {
    private static final String ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
    private static final long CODE_MS = 5 * 60_000;
    private static final long ATTEMPT_MS = 30_000;
    private static final long PROVED_MS = 60_000;
    private static final long TRIES_MS = 60_000;
    private static final int TRIES = 5;
    private static final int PLACES = 8;

    private static final class Attempt {
        byte[] id;
        String code;
        String name;
        byte[] transcript;
        byte[] secret;
        long since;
    }

    private static final class Proved {
        Keys keys;
        long since;
    }

    private static final class Tries {
        int count;
        long since;
    }

    private final byte[] tv;
    private final String tvName;
    private final LongSupplier clock;
    private final ReentrantLock slow = new ReentrantLock(true); // one PBKDF2 at a time, first come, first served
    private final Map<String, Attempt> attempts = new LinkedHashMap<>(); // by address, the oldest first
    private final Map<String, Proved> proved = new LinkedHashMap<>(); // by pairing id, the oldest first
    private final Map<String, Tries> tries = new HashMap<>();
    private final Set<String> waiting = new HashSet<>();
    private String code;
    private long codeSince;

    /** clock: milliseconds that also count while the TV sleeps. */
    Pairing(byte[] tv, String tvName, LongSupplier clock) {
        this.tv = tv;
        this.tvName = tvName;
        this.clock = clock;
    }

    /** The pairing screen is shown. */
    synchronized void open() {
        attempts.clear();
        StringBuilder s = new StringBuilder();
        for (int i = 0; i < 8; i++) s.append(ALPHABET.charAt(Wire.randomBelow(ALPHABET.length())));
        code = s.toString();
        codeSince = clock.getAsLong();
    }

    /** The pairing screen is gone. */
    synchronized void close() {
        attempts.clear();
        code = null;
    }

    /** The code to show, or null. It is a new one after 5 minutes. */
    synchronized String code() {
        if (code != null && clock.getAsLong() - codeSince >= CODE_MS) open();
        return code;
    }

    synchronized Answer start(String address, byte[] body) {
        if (blocked(address)) return new Answer(429);
        KeyPair own = Keys.newKeyPair();
        Attempt a = new Attempt();
        byte[] other;
        try {
            Map<String, String> form = Wire.readForm(body);
            other = Wire.unhex(form.get("key"), 65);
            a.name = Wire.readName(form);
            a.secret = Keys.sharedSecret(own, other);
        } catch (Invalid e) {
            return new Answer(400);
        }
        a.code = code();
        if (a.code == null) return new Answer(410);
        a.id = Wire.random(16);
        a.since = clock.getAsLong();
        byte[] key = Keys.publicBytes(own);
        a.transcript = Keys.transcript(other, a.name, key, tv, a.id, tvName);
        attempts.remove(address);
        attempts.put(address, a);
        trim(attempts);
        return new Answer(200, "key", Wire.hex(key), "tv", Wire.hex(tv), "attempt", Wire.hex(a.id), "name", tvName);
    }

    Answer finish(String address, byte[] body) {
        Attempt a;
        byte[] proof;
        synchronized (this) {
            if (blocked(address) || waiting.contains(address) || waiting.size() >= PLACES) return new Answer(429);
            byte[] id;
            try {
                Map<String, String> form = Wire.readForm(body);
                id = Wire.unhex(form.get("attempt"), 16);
                proof = Wire.unhex(form.get("proof"), 32);
            } catch (Invalid e) {
                return new Answer(400);
            }
            code(); // a code that is too old ends its attempts
            a = attempts.get(address);
            if (a == null || !MessageDigest.isEqual(a.id, id) || clock.getAsLong() - a.since >= ATTEMPT_MS) return new Answer(410);
            attempts.remove(address);
            Tries t = tries.computeIfAbsent(address, x -> new Tries());
            if (t.count++ == 0) t.since = clock.getAsLong();
            waiting.add(address);
        }
        Keys.Derived derived;
        try {
            slow.lock();
            try {
                derived = Keys.derive(a.secret, a.code, a.transcript, a.name);
            } finally {
                slow.unlock();
            }
        } finally {
            synchronized (this) {
                waiting.remove(address);
            }
        }
        synchronized (this) {
            if (!MessageDigest.isEqual(derived.finish, proof)) return new Answer(403);
            Tries t = tries.get(address);
            if (t != null && --t.count == 0) tries.remove(address);
            Proved p = new Proved();
            p.keys = derived.keys;
            p.since = clock.getAsLong();
            proved.put(Wire.hex(p.keys.pairing), p);
            trim(proved);
            return new Answer(200);
        }
    }

    /** The keys of a pairing that waits for its first order, or null. */
    synchronized Keys waitingFor(String pairing) {
        Proved p = proved.get(pairing);
        return p == null || clock.getAsLong() - p.since >= PROVED_MS ? null : p.keys;
    }

    /** The first order was right, so the pairing is saved and the code has done its work. */
    synchronized void saved(String pairing) {
        proved.remove(pairing);
        close();
    }

    private boolean blocked(String address) {
        long now = clock.getAsLong();
        tries.values().removeIf(t -> now - t.since >= TRIES_MS);
        Tries t = tries.get(address);
        return t != null && t.count >= TRIES;
    }

    private static void trim(Map<String, ?> places) {
        if (places.size() > PLACES) places.remove(places.keySet().iterator().next());
    }
}
