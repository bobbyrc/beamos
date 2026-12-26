# Beamos and the Beamos app on a TV

Version 1. How a Beamos server pairs with the app on a TV and gives it orders. Nothing here depends on Android, so an app for another system can use the same messages. [`vectors.txt`](vectors.txt) holds one worked example of every value; each implementation tests itself against it.

"TV" means the app on the TV. The home network is not trusted: somebody there can read, change, hold back and invent messages.

## Notation

- `fields(a, b, …)`: each part as its length in 4 bytes, big endian, followed by the part.
- `HMAC(key, data)`: HMAC-SHA256. `random(n)`: n bytes from the system's secure random source.
- Texts are UTF-8. Keys, ids, numbers and proofs in a body or header are written as lowercase hex; capital letters are refused.
- A name is 1 to 40 Unicode code points, not trimmed or normalised, without unpaired surrogates, without control characters (U+0000–001F, U+007F–009F) and without characters that change the writing direction (U+202A–202E, U+2066–2069).

## Transport

Plain HTTP/1.1 on TCP port 18790, open only while the app is open. One request per connection. A `POST` has a `Content-Length`; chunked bodies are refused.

Bodies, in both directions, are `application/x-www-form-urlencoded`: empty, or 1 to 16 `name=value` pairs joined by `&`. Letters, digits and `*-._~` stand for themselves, `+` for a space, and every other byte is `%` with two hex digits, capital or small. An escape that was not needed, such as `%41`, is accepted. Anything else, an empty name, a name that appears twice, or bytes that are not UTF-8 make the body invalid. Unknown names are ignored, and so is `Content-Type`.

The TV checks every request in this order:

1. Size: 413 for a request line with headers, or a body, over the [limit](#limits); the connection may also just close. 400 for something that is not such a request, and for an `X-Beamos…` header that appears twice.
2. 403 without the header `X-Beamos: 1`, or with a `Host` that does not have the form of an IPv4 address with a port. A web page cannot send the header to another address, and the `Host` rule stops a page whose own name was pointed at the TV.
3. 404 for every method and path that is not in this document.
4. The rules of the path, below.

An answer without a proof has no meaning beyond the message that Beamos shows, and has an empty body unless this document gives it one.

## `GET /v1/hello`

Not proved by anything. It is a hint for finding the TV, and the source of the one-time number.

| Field | Meaning |
|---|---|
| `tv` | the TV's id, `random(16)` made when the app is installed |
| `name` | the TV's name |
| `number` | the current one-time number, 16 bytes |
| `code` | `1` while a pairing code is on the screen, otherwise `0` |

Beamos gives an order only if `tv` is the id it paired with. Otherwise another TV has that address, and Beamos looks for the right one.

## Pairing

The TV shows a code of 8 characters from `ABCDEFGHJKLMNPQRSTUVWXYZ23456789`, each chosen with secure randomness and shown in two groups of four. The code is never sent. The person types it in Beamos, which accepts lower case, spaces and hyphens. The code has no 0, O, 1 or I, and Beamos says so when one is typed: none of them can be read as another character with certainty.

Beamos starts only when it has the code, so both messages follow each other at once.

1. `POST /v1/pair/start` with `key`, a fresh P-256 public key B (65 bytes, uncompressed), and `name`, the name of this Beamos.
2. The TV answers 200 with `key`, its own fresh public key T for this attempt, `tv`, `attempt` = `random(16)`, and `name`.
3. `POST /v1/pair/finish`, from the same address, with `attempt` and `proof` = `HMAC(k1, H)`. The TV checks it and answers 200.
4. Beamos sends a `state` [order](#orders) with the new keys. The right proof on the order makes the TV save the pairing, and the right proof on the answer makes Beamos save it.

Each side refuses a public key that is not a point on the curve. Both compute:

```
H   = SHA-256(fields("beamos-tv/1 pairing", B, name of Beamos, T, tv, attempt, name of the TV))
Z   = the x coordinate of the P-256 shared point, 32 bytes
P   = PBKDF2-HMAC-SHA256(code as 8 capital ASCII characters, salt H, 200000 rounds, 32 bytes)
S   = HMAC(H, Z followed by P)
key(label) = HMAC(S, label followed by the byte 01)

k1         = key("beamos-tv/1 finish")
order key  = key("beamos-tv/1 order")
answer key = key("beamos-tv/1 answer")
pairing id = the first 16 bytes of key("beamos-tv/1 pairing id")
```

`S` and `key` are HKDF-SHA256 (RFC 5869) with the salt H and one label per key. H is the salt of PBKDF2 so that the slow part cannot be computed in advance: Beamos' key is new each time, whoever plays the TV.

Somebody who plays the TV towards Beamos receives message 3 and can test guesses of the code against it on another computer. That is why the slow part and the short life of the code matter: a code found later is worth nothing, because nobody has saved keys from that attempt.

**Life of a code.** 5 minutes, or until a pairing is saved. While the app still shows the pairing screen, a new code follows. A code does not end after wrong proofs: the limit per address and PBKDF2, one at a time, allow far too few guesses, and otherwise anybody could change the code while a person types it.

**Life of an attempt.** It belongs to the code that was shown at `start` and ends with it. It waits 30 seconds for `finish`, and the code must still be alive then; both count when that request has arrived. It takes one valid `finish`, right or wrong. After a right one it waits 60 seconds for the first proved order, still not saved. It pushes out no saved pairing before that. A pairing that fails, or that either side abandons, leaves nothing stored. One exception cannot be avoided: when the answer to the first order is lost, the TV can keep a pairing that Beamos does not have. The person can remove it there.

Beamos sends the `state` order also when no answer to `finish` arrives.

| Checks, in this order | `start` | `finish` |
|---|---|---|
| Too many tries, or no free place, see [Limits](#limits) | 429 | 429 |
| Body or a field is not valid; the attempt stays | 400 | 400 |
| No code is shown, or the attempt is unknown or over | 410 | 410 |
| Wrong proof | | 403 |

## Orders

Beamos reads `number` from `/v1/hello` and sends a `POST` with these headers:

| Header | Content |
|---|---|
| `X-Beamos-Pairing` | the pairing id |
| `X-Beamos-Number` | the one-time number |
| `X-Beamos-Nonce` | `random(16)`, new for every request |
| `X-Beamos-Proof` | `HMAC(order key, fields("beamos-tv/1 order", method, path, pairing id, number, nonce, body))` |

The method and the path are ASCII, exactly as sent. The path has no query. The pairing id, the number and the nonce are their 16 bytes, and the body is its exact bytes.

The TV carries out orders one after another. Steps 2 to 5 of one order are finished before another order begins them.

1. A header is missing or not valid: 400. It takes the pairing id only to find the keys. Unknown id or wrong proof: 401. Neither has a proof. Nothing else of the request is read before this. If the keys belong to an attempt with a right `finish`, the TV saves the pairing now, whatever the later steps answer.
2. The proof equals that of the last order of this pairing that reached step 4, also one answered with an error: it sends the same answer again and does nothing. So a repeated copy never looks like an order that was refused.
3. The number is not valid: 409 with `error=number` and the current `number`.
4. It makes all numbers void.
5. It carries out the order. A body or field that is not valid: 400 with `error=form`.

Every answer from step 2 on has the header `X-Beamos-Proof` = `HMAC(answer key, fields("beamos-tv/1 answer", proof of the order, status as 3 ASCII digits, body))`. Beamos ignores an answer without a right proof. The nonce makes sure that the answer belongs to this request and not to an earlier one.

Beamos sends one order at a time to a TV. After a proved `error=number` it sends the order again with the new number and a new nonce, at most 3 times in all. A 401 makes Beamos say that the TV needs pairing; somebody in the network can cause that message, and nothing more.

**One-time number.** `random(16)`, valid for less than 20 seconds from the moment it was made, by a clock that also runs while the TV sleeps. When one is needed for an answer, and there is none or the newest is 10 seconds old or older, the TV makes a new one; the one before stays valid for the rest of its 20 seconds. Making all void (step 4) leaves none. So an order that somebody holds back is worthless after 20 seconds.

| Path | Body | Answer |
|---|---|---|
| `/v1/play` | `url`, and `takeover` = `1` when a person started this, otherwise `0` | 200. 400 `error=url`. 409 `error=busy` when another Beamos plays and `takeover` is `0` |
| `/v1/stop` | empty | 200. It ends only what this Beamos plays |
| `/v1/state` | empty | 200 with `playing` = `none`, `yours` or `other`, and `app`, the app's version |
| `/v1/forget` | empty | 200. The TV ends what this Beamos plays and deletes the pairing. The answer is still proved with the old keys |

`url` is `http://<host>:<port>/<64 lowercase hex characters>/player`: the host is an IPv4 address or a name of ASCII letters, digits, dots and hyphens, the port is 1 to 65535, and nothing follows. `http` is lower case and the port has no leading zero. The app opens no other address and opens nothing without a proved order. Data that comes with a DIAL launch is ignored.

While it shows that page, the app asks for it with `HEAD` every 15 seconds. When no answer was 200 for 5 minutes, that Beamos is gone, and the app closes as after a stop. The page answers 200 as long as the stream exists, so a pause or a cut source does not count.

## Pairings on the TV

The TV keeps the 8 pairings that were used last. Used means saved, or an order that reached step 4. It shows their names, and the person can remove each. The keys are in the app's private storage and are left out of backups.

## Limits

A client that sends nothing, or too much, must not keep out another one.

| Limit | Value |
|---|---|
| Request line and headers | 4096 bytes |
| Body, in either direction | 2048 bytes |
| Time to send a whole request, from the connection on | 5 seconds, then it is closed without an answer |
| Open connections of one address | 4; the next one is closed at once |
| Open connections in all | 32; the one that has waited longest for its request is closed, or the new one if all have sent theirs |
| Attempts before `finish` | 1 per address, a new one replaces it; 8 in all, the oldest goes |
| Tries of one address | 5 `finish` for an open attempt in a minute, counted from the first and when the request arrives, then 429 for `start` and `finish`. A right proof is taken off again |
| `finish` that wait for PBKDF2 | 1 per address, 8 in all, then 429 |
| PBKDF2 | one at a time, in the order of arrival, only for an open attempt. It must take less than 2 seconds on the slowest TV, so that 8 waiting ones fit in Beamos' 20 seconds |
| Attempts with a right proof | 8, the oldest goes |
| Beamos waits for an answer | 5 seconds, for `finish` 20 seconds |

Somebody with many addresses can still fill these limits. That can delay a real client but cannot open or control anything.

## Comparing

Proofs and codes are compared in constant time, on both sides. Keys, codes, proofs and player addresses are never written to a log.
