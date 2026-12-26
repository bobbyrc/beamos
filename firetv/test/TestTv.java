package io.github.bobbyrc.beamos.tv;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.math.BigInteger;
import java.net.BindException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.security.KeyFactory;
import java.security.KeyPair;
import java.security.interfaces.ECPublicKey;
import java.security.spec.ECPoint;
import java.security.spec.ECPrivateKeySpec;
import java.security.spec.ECPublicKeySpec;
import java.util.Arrays;
import java.util.HashMap;
import java.util.Map;

/** The TV's side on plain Java. It checks the worked example, then serves on loopback and takes commands from test_app.py. */
final class TestTv {
    private static Map<String, String> example;
    private static volatile long skipped;
    private static volatile String shown = "nothing";
    private static volatile long playing;
    private static String stored;

    public static void main(String[] args) throws Exception {
        example = new HashMap<>();
        for (String line : Files.readAllLines(Paths.get(args[0]), StandardCharsets.UTF_8)) {
            if (!line.startsWith("#")) example.put(line.substring(0, line.indexOf(" = ")), line.substring(line.indexOf(" = ") + 3));
        }
        example();
        String tv40 = new String(new char[40]).replace("\0", "\ud83d\udcfa");
        for (String[] c : new String[][] {{" Den\nTV\u202e ", "DenTV"}, {null, "Fire TV"}, {"\u0000", "Fire TV"}, {tv40 + "x", tv40}, {"a\ud800b", "ab"}}) {
            if (!Wire.cleanName(c[0], "Fire TV").equals(c[1])) throw new AssertionError("name " + c[1]);
        }
        System.out.println("example right");

        byte[] tv = Wire.random(16);
        Pairing pairing = pairing(tv);
        Orders orders = orders(pairing);
        Server server = new Server(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), tv, "Living Room TV", pairing, orders);
        System.out.println(server.port());
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        for (String line; (line = in.readLine()) != null; ) {
            if (line.equals("open")) {
                pairing.open();
                System.out.println(pairing.code());
            } else if (line.equals("code")) {
                System.out.println(pairing.code());
            } else if (line.startsWith("skip ")) {
                skipped += Long.parseLong(line.substring(5));
                System.out.println("ok");
            } else if (line.equals("shown")) {
                System.out.println(shown);
            } else if (line.equals("restart")) { // the app is closed and opened: only what was stored is left
                int port = server.port();
                server.close();
                pairing = pairing(tv);
                orders = orders(pairing);
                for (int tries = 1; ; tries++) {
                    try {
                        server = new Server(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), port), tv, "Living Room TV", pairing, orders);
                        break;
                    } catch (BindException e) { // the closed one can still have the port, for the app too
                        if (tries == 50) throw e;
                        Thread.sleep(100);
                    }
                }
                System.out.println("ok");
            } else if (line.startsWith("ended ")) { // the video before the current one: "ended -1"
                orders.ended(playing + Long.parseLong(line.substring(6)));
                System.out.println("ok");
            } else if (line.startsWith("watch ")) {
                new Contact(line.substring(6), 20, TestTv::now, () -> shown = "gone").start();
                System.out.println("ok");
            } else if (line.equals("names")) {
                System.out.println(orders.names().values());
            } else if (line.equals("remove first")) {
                orders.remove(orders.names().keySet().iterator().next());
                System.out.println("ok");
            } else if (line.equals("stored")) {
                System.out.println(stored == null || stored.isEmpty() ? 0 : stored.split("\n").length);
            }
        }
        server.close();
    }

    private static Pairing pairing(byte[] tv) {
        return new Pairing(tv, "Living Room TV", TestTv::now);
    }

    private static Orders orders(Pairing pairing) {
        return new Orders(pairing, new Orders.Screen() {
            @Override
            public void play(String url, long number) {
                shown = url;
                playing = number;
            }

            @Override
            public void stop() {
                shown = "nothing";
            }

            @Override
            public void paired(String name) {
                shown = "paired " + name;
            }
        }, new Orders.Store() {
            @Override
            public String load() {
                return stored != null && stored.endsWith("\n") ? stored + "    " : stored; // Android's preferences file does this
            }

            @Override
            public void save(String pairings) {
                stored = pairings;
            }
        }, "test", TestTv::now);
    }

    private static long now() {
        return System.nanoTime() / 1_000_000 + skipped;
    }

    private static byte[] value(String name) throws Exception {
        return Wire.unhex(example.get(name), example.get(name).length() / 2);
    }

    private static void same(String name, byte[] actual) throws Exception {
        if (!Arrays.equals(value(name), actual)) throw new AssertionError(name + " is " + Wire.hex(actual));
    }

    private static void example() throws Exception {
        ECPublicKey any = (ECPublicKey) Keys.newKeyPair().getPublic();
        KeyFactory factory = KeyFactory.getInstance("EC");
        byte[] own = value("tv public key");
        KeyPair pair = new KeyPair(
                factory.generatePublic(new ECPublicKeySpec(new ECPoint(new BigInteger(1, Arrays.copyOfRange(own, 1, 33)), new BigInteger(1, Arrays.copyOfRange(own, 33, 65))), any.getParams())),
                factory.generatePrivate(new ECPrivateKeySpec(new BigInteger(1, value("tv private key")), any.getParams())));
        same("tv public key", Keys.publicBytes(pair));
        byte[] secret = Keys.sharedSecret(pair, value("beamos public key"));
        same("shared secret", secret);
        byte[] h = Keys.transcript(value("beamos public key"), example.get("beamos name"), own, value("tv id"), value("attempt"), example.get("tv name"));
        same("transcript", h);
        same("slow hash", Keys.slowHash(example.get("code"), h));
        Keys.Derived d = Keys.derive(secret, example.get("code"), h, example.get("beamos name"));
        same("finish proof", d.finish);
        same("pairing id", d.keys.pairing);
        same("order key", d.keys.order);
        same("answer key", d.keys.answer);
        byte[] order = d.keys.orderProof(example.get("order method"), example.get("order path"), value("order number"), value("order nonce"), Wire.ascii(example.get("order body")));
        same("order proof", order);
        same("answer proof", d.keys.answerProof(order, Integer.parseInt(example.get("answer status")), Wire.ascii(example.get("answer body"))));
    }
}
