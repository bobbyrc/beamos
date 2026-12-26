package io.github.bobbyrc.beamos.tv;

import io.github.bobbyrc.beamos.tv.Wire.Answer;
import io.github.bobbyrc.beamos.tv.Wire.Invalid;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.function.LongSupplier;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** The saved pairings and the orders proved with them. One order runs after another: every method holds the lock. */
final class Orders {
    /** What the orders do to the screen. Called with the lock held, so it must not wait. */
    interface Screen {
        /** number: for ended(), so that the end of an old video is not taken for the end of this one. */
        void play(String url, long number);

        void stop();

        void paired(String name);
    }

    /** Where the pairings are kept. */
    interface Store {
        /** null when nothing was saved. */
        String load();

        void save(String pairings);
    }

    private static final class Number {
        byte[] value;
        long made;
    }

    private static final class Last {
        byte[] proof;
        Answer answer;
    }

    private static final Pattern PLAYER = Pattern.compile("http://[A-Za-z0-9.-]+:([1-9][0-9]{0,4})/[0-9a-f]{64}/player");
    private static final int PAIRINGS = 8;
    private static final long NEW_NUMBER_MS = 10_000;
    private static final long NUMBER_MS = 20_000;

    private final Pairing pairing;
    private final Screen screen;
    private final Store store;
    private final String version;
    private final LongSupplier clock;
    private final LinkedHashMap<String, Keys> saved = new LinkedHashMap<>(); // by pairing id, the last used at the end
    private final Map<String, Last> last = new HashMap<>();
    private Number newest;
    private Number before;
    private String playing; // the pairing id whose video is shown
    private long plays;

    Orders(Pairing pairing, Screen screen, Store store, String version, LongSupplier clock) {
        this.pairing = pairing;
        this.screen = screen;
        this.store = store;
        this.version = version;
        this.clock = clock;
        String text = store.load();
        if (text == null) return;
        try {
            for (String line : text.split("\n")) {
                if (line.isEmpty()) continue;
                Map<String, String> form = Wire.readForm(Wire.ascii(line));
                Keys k = new Keys(Wire.readName(form), Wire.unhex(form.get("pairing"), 16), Wire.unhex(form.get("order"), 32), Wire.unhex(form.get("answer"), 32));
                saved.put(form.get("pairing"), k);
            }
        } catch (Invalid e) {
            saved.clear(); // damaged: the person pairs again
        }
    }

    /** The current one-time number. */
    synchronized byte[] number() {
        long now = clock.getAsLong();
        if (newest == null || now - newest.made >= NEW_NUMBER_MS) {
            before = newest;
            newest = new Number();
            newest.value = Wire.random(16);
            newest.made = now;
        }
        return newest.value;
    }

    private boolean valid(byte[] number) {
        long now = clock.getAsLong();
        for (Number n : new Number[] {newest, before}) {
            if (n != null && now - n.made < NUMBER_MS && MessageDigest.isEqual(n.value, number)) return true;
        }
        return false;
    }

    /** The headers are as they came, null when missing. */
    synchronized Answer order(String method, String path, String id, String numberText, String nonceText, String proofText, byte[] body) {
        byte[] number;
        byte[] nonce;
        byte[] proof;
        try {
            Wire.unhex(id, 16);
            number = Wire.unhex(numberText, 16);
            nonce = Wire.unhex(nonceText, 16);
            proof = Wire.unhex(proofText, 32);
        } catch (Invalid e) {
            return new Answer(400);
        }
        Keys keys = saved.get(id);
        boolean first = keys == null;
        if (first) keys = pairing.waitingFor(id);
        if (keys == null || !MessageDigest.isEqual(keys.orderProof(method, path, number, nonce, body), proof)) return new Answer(401);
        if (first) {
            used(id, keys);
            pairing.saved(id);
            screen.paired(keys.name);
        }
        Last l = last.get(id);
        if (l != null && MessageDigest.isEqual(l.proof, proof)) return l.answer;
        if (!valid(number)) return proved(keys, proof, new Answer(409, "error", "number", "number", Wire.hex(number())));
        newest = null;
        before = null;
        used(id, keys);
        l = new Last();
        l.proof = proof;
        l.answer = proved(keys, proof, carryOut(path, id, body));
        if (saved.containsKey(id)) last.put(id, l);
        return l.answer;
    }

    /** The video of this number ended on the TV: Back, Home, another app or an error. */
    synchronized void ended(long number) {
        if (number == plays) playing = null;
    }

    /** The names of the paired Beamos servers by pairing id, the last used first. */
    synchronized Map<String, String> names() {
        List<Keys> all = new ArrayList<>(saved.values());
        Collections.reverse(all);
        Map<String, String> names = new LinkedHashMap<>();
        for (Keys k : all) names.put(Wire.hex(k.pairing), k.name);
        return names;
    }

    private static Answer proved(Keys keys, byte[] proof, Answer a) {
        return new Answer(a.status, a.body, keys.answerProof(proof, a.status, a.body));
    }

    private Answer carryOut(String path, String id, byte[] body) {
        Map<String, String> form;
        try {
            form = Wire.readForm(body);
        } catch (Invalid e) {
            return new Answer(400, "error", "form");
        }
        boolean own = id.equals(playing);
        switch (path) {
            case "/v1/play":
                String url = form.get("url");
                String takeover = form.get("takeover");
                if (url == null || !"0".equals(takeover) && !"1".equals(takeover)) return new Answer(400, "error", "form");
                Matcher m = PLAYER.matcher(url);
                if (!m.matches() || Integer.parseInt(m.group(1)) > 65535) return new Answer(400, "error", "url");
                if (playing != null && !own && takeover.equals("0")) return new Answer(409, "error", "busy");
                playing = id;
                screen.play(url, ++plays);
                return new Answer(200);
            case "/v1/state":
                return new Answer(200, "playing", playing == null ? "none" : own ? "yours" : "other", "app", version);
            case "/v1/forget":
                remove(id);
                return new Answer(200);
            default: // "/v1/stop"; Server lets no other path in
                if (own) stop();
                return new Answer(200);
        }
    }

    private void stop() {
        playing = null;
        screen.stop();
    }

    synchronized void remove(String id) {
        if (id.equals(playing)) stop();
        saved.remove(id);
        last.remove(id);
        save();
    }

    private void used(String id, Keys keys) {
        String newestUsed = null;
        for (String other : saved.keySet()) newestUsed = other;
        if (id.equals(newestUsed)) return;
        saved.remove(id);
        saved.put(id, keys);
        if (saved.size() > PAIRINGS) remove(saved.keySet().iterator().next());
        else save();
    }

    private void save() {
        StringBuilder s = new StringBuilder();
        for (Keys k : saved.values()) {
            if (s.length() > 0) s.append('\n'); // none at the end: Android's preferences file adds spaces after it
            s.append(new String(Wire.form("name", k.name, "pairing", Wire.hex(k.pairing), "order", Wire.hex(k.order), "answer", Wire.hex(k.answer)), java.nio.charset.StandardCharsets.US_ASCII));
        }
        store.save(s.toString());
    }
}
