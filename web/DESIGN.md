# Beamos web UI: design

This file explains what the browser page looks like and why each choice was made, including the
options that were turned down. The page is plain HTML, CSS and JavaScript in
`web/beamos_web/static/`, with no framework and no build step. Behaviour that the server
enforces (cast phases, error codes, polling rules) is specified in `SPEC.md`; this file covers
the screen. A plugin can add its own part to the screen; its design lives in its own README
(see [PLUGINS.md](PLUGINS.md)).

## Who uses it and for what

One person on a phone or a laptop, a few times a week. They are not browsing for
pleasure: they want the stream on the TV as fast as possible and then they put the phone down.

Jobs, most frequent first:

1. **Find a stream and cast it.** Open the page, choose something from a source, or paste a link,
   cast to a TV.
2. **Check what is happening.** Is it starting, playing, failed? Why?
3. **Stop it**, or **move it** to another TV (from the living room to the bedroom). TVs are Apple
   TVs (Beamos plays the stream over AirPlay) or Rokus (also over AirPlay) or Chromecasts and Google TVs (the
   stream plays in the device's own cast player) or Fire TVs (the stream plays in the TV's own Silk browser); up to 8 of
   them, of four kinds.
4. **Cast a link** found elsewhere (a webpage or `.m3u8` address).
5. Rarely: **add a TV** by picking it from a search, or by its address when the search does not find it (pair an Apple TV or a Roku with a PIN, add a Chromecast, or add a Fire TV and approve it on the TV), pair
   an Apple TV again after it forgot the pairing, remove one, **limit who can play streams**,
   **change the password**, sign out.

Everything follows from this: the list of what to cast and the cast status get the space and
attention; settings are one tap away but out of the way.

## Principles applied

- **Tell the truth about state.** A failed status poll keeps the last answer and says how old it
  is. Nothing shows a green "fine" for "no data".
- **One thing stands out per view.** On Watch it is the cast status card.
- **Never colour alone.** Every status has an icon shape and words as well as a colour.
- **Every state is designed**, including empty, loading, partly broken and error states, and
  each one offers a next step.
- **Motion only when it explains something.** The full list is under "Motion".

## Layout and navigation

Three views, switched with the address fragment: `#/` (Watch, the default), `#/plugins` and `#/settings`.
With a plugin source, Watch also has one address per tab: `#/watch/link` for the stream link and
`#/watch/<source id>` for each source. The fragment names only the view and the tab; nothing secret and
no filter state goes in the address. Back and Forward move between views and tabs because the fragment is
in the history.

*Why fragments:* the server serves one page and there are no other page routes. Fragments
give working Back, bookmarks and deep links for free with no server change.

*Rejected:* a hamburger menu (hides the second view behind a tap and is used less), tabs for the views at
the bottom of the phone screen (so few destinations do not justify permanent chrome that covers the
list).

**Updated notice.** When the server has newer page files than the ones a tab loaded, a line under the header, on every view, says
`Beamos was updated.` with the button `Reload`. While something plays on this device it adds `Reloading stops what plays on this device.`
It takes no focus, is read out once, and is not over anything. *Why the page does not reload by itself:* a form may be half
filled in, or something may play here. *Not for plugins:* the page reloads by itself after a plugin change, and the notice would
show for a moment to the person who made it.

**Header**, on every view: the compact icon and the name in the wordmark style on the left, then three links, `Watch`, `Plugins` and `Settings`, as a
small text navigation with the current one marked (`aria-current="page"`, bold text and a 2 px
underline). Under 480 px the name is visually hidden and only the icon shows; the name stays in the page for screen readers.
The three links fit a 320 px screen without horizontal scrolling. Sign out lives in Settings: it is rare, and keeping it out of the header leaves room
on a 320 px screen. The compact icon is used here because the brand guidelines require it below 48 px.

**Source.** A plugin can register a *source*: a second way to choose what to cast, with its own
side part and main part. Each source is one tab on Watch, beside `Stream link`. Without a source the
page is the stream-link form alone. The source's layout and copy belong to the plugin.

**Watch, laptop (1024 px and wider), with a source:** two columns. The left one is a sidebar (22 rem,
sticky so it stays in view while a list scrolls) with the status card, the `Cast to` control and the list
of tabs under its heading. The right one shows the selected tab only: the stream-link form (at most
40 rem wide, so the field and button do not stretch), or a source's side part with its main part under it.

**Watch, phone (under 1024 px), with a source:** one column, in this order:

1. The player, while something plays on this device (see The player). On a laptop it is above the tab's content.
2. Cast status card.
3. `Cast to` target control (only when there is more than one thing to choose), which opens the device picker.
4. The heading `Choose what to cast`, with the tabs as one row directly under it. The heading stays put
   while the row scrolls.
5. The selected tab.

The row never wraps. When the tabs do not fit, it scrolls sideways inside itself and keeps the selected
tab in view; the page itself never scrolls sideways.

**Watch without a source:** one column at most 40 rem wide, the same as Settings, with the status card,
the target control and the link form. There is no tab list and no heading for it, because a list with one
tab is noise, and the address stays `#/`.

What is kept above the tabs on a phone, and why:

- The status card: it is the one thing that must stand out, and Stop must never need a scroll.
  During a cast it grows (steps, Stop, Move) and stays at the top, so Stop is always on screen;
  the list starts lower, which is the right trade while something is starting or playing.
- The target control: every `Cast to <TV>` button names the chosen TV, but this is where it is
  changed, and choosing the TV before the item is the natural order. It belongs to every tab, so it
  is not inside one.

*Why tabs at every width:* the person uses one path at a time. Showing every source at once on a laptop
stacked them, so the second one started below the end of the first one's list. One tab at a time gives
each source the full width, and the phone and the laptop work the same way. The status stays visible in the
sidebar while a long list scrolls, which is when you most want to see "Playing on Living Room".

**The tabs** are `Stream link` first, then the sources in the order they registered. The core tab has a
fixed place, whatever is installed. They are links in a `nav`, with `aria-current="page"` on the selected
one. The visible heading `Choose what to cast` sits directly above them and names the `nav`: without it, it
was not clear that the tabs lead to more things to cast. It looks like the `Cast to` label, because the two
are the two choices of a cast. *Why not an ARIA tablist:* the tabs change the address, so they are links:
they open in a new window, and they work with Tab and Enter. The selected tab has a bar in the accent
colour (at its left in the sidebar, under it in the row), a soft background and darker text; the bar is a
shape, so the tab is never told by colour alone. In the sidebar the other tabs have the background and
border of a secondary button, because as plain text in a column they did not look clickable.

**Which tab opens.** `#/` opens the tab used last in this browser, else the first source, else the
stream link. An unknown tab address does the same. The address is then replaced, not added, so Back never
lands on an address that sends the person forward again. The id of the last tab is the only thing the page
stores in the browser (`localStorage`, key `beamos.watchTab`). *Why store it:* most people use one source,
and it should not cost a tap at every visit; an id says nothing about what was watched. If storage is
blocked, the tab lasts until the page is closed. With no source installed nothing is stored, so the choice
is still there when a plugin comes back.

The header's `Watch` link stays `#/` and is marked current on every tab. On Watch it does nothing: the
person is already there, and an extra history entry would only make Back seem broken.

**Switching tabs** hides a panel and never rebuilds it, so typed text stays. Focus stays on the tab link;
only a change of view moves it to the page heading. If Back hides the panel that had the focus, the focus
goes to the selected tab. A tab chosen from far down a long list opens at its top.

**Settings:** one column, at most 40 rem wide, four sections: TVs, Who can play streams,
Password, Account.

## Cast status card

What it is: a raised card at the top of Watch that always says what Beamos is doing right now.
It is the single most important thing on the page, because the TV is often across the room and
the page is the only place errors appear.

Anatomy, top to bottom:

- **Icon and title** (18 px, semibold). The icon is a shape that differs per kind of state, so
  the state can be read without colour: outline circle = ready, spinning ring = working,
  triangle = playing, cross in a circle = failed, square = stopped or ended, filled circle = a
  stream started somewhere else, two arrows = moving.
- **Detail** (secondary text), for example `This can take up to 90 seconds. You can close this
  page.`
- **Progress steps**, only while a cast is starting: `TV`, `Stream`, `Play`, shown as three short
  bars with labels under them. Done steps are filled, the current one is filled and pulses,
  later ones are empty. *Why:* the wait can last 90 seconds; knowing it has moved from "checking
  the TV" to "waiting for the stream" tells the person the TV part already worked, which is
  the question they would otherwise ask. The stream starts while the TV is checked and woken, and the
  card shows the TV's step until the TV is ready, so `Stream` never claims more than is true. Opening the
  player while the stream still starts belongs to the TV's step. When the stream is ready first, the card
  goes from the TV's step to `Play`. The bars are hidden from screen readers because the
  title already says the same thing in words.
- **Actions** in a row: `Change device` (secondary) while playing, and `Stop stream`
  (secondary with danger-coloured text) whenever there is something to stop. Errors from these
  buttons appear under them.
- **Service line** (small): `Service online`, `Service offline` (danger), or `Status may be out of
  date. Last update 12 s ago.` (warning) when polls fail.

Every state the card can show. The title says what is happening in a few words; the detail says
what it means for the person, or what to do next.

| State | Icon | Title | Detail |
|---|---|---|---|
| nothing cast, relay idle | ready | `Ready` | `Paste a stream link.`, or `<readyHint> or paste a stream link.` when a source gives a hint (see [PLUGINS.md](PLUGINS.md)). After a relay failure it starts `The last stream failed. <error>` |
| relay has a stream this page did not start | elsewhere | `A stream is running` | `Started somewhere else. Stop it to cast something new.` |
| `starting_stream` (first, usually for well under a second) | working | `Starting stream…` | |
| `checking_tv` | working | `Checking <TV>…` | `Making sure nothing is playing.` |
| `waking_tv` (Apple TV, Roku and Fire TV; a Chromecast has no wake step) | working | `Waking <TV>…` | |
| `waiting_for_stream` | working | `Waiting for the stream… 12 s` | `This can take up to 90 seconds. You can close this page.` |
| `launching` while the stream still starts, any TV | working | `Opening the player on <TV>…` | |
| `launching`, Apple TV | working | `Starting playback on <TV>…` | |
| `launching`, Chromecast | working | `Starting playback on <TV>…` | |
| `launching`, Fire TV | working | `Starting playback on <TV>…` | |
| `reconnecting`, any TV (a stall or a lost connection being healed) | working | `Reconnecting to <TV>…` | `Playback stalled or the connection dropped. Trying to get it back for up to 2 minutes.` |
| `playing`, Apple TV | playing | `Playing on <TV>` | `Playing over AirPlay.`, plus ` Reconnecting…` while the relay recovers or the TV shows the reconnecting screen |
| `playing`, Chromecast | playing | `Playing on <TV>` | `Opened in the built-in cast player.`, plus ` Reconnecting…` while the relay recovers or the TV shows the reconnecting screen |
| `playing`, Fire TV | playing | `Playing on <TV>` | `Playing in the TV's Silk browser.`, plus ` Reconnecting…` while the relay recovers or the TV shows the reconnecting screen |
| `playing`, relay stream failed | failed | `Stream failed` | `<error> Stop it to cast something new.` |
| `playing` with `moveError` | playing | `Playing on <TV>` | the playing detail above and a warning note: `Couldn't move to <new TV>. <server message>` |
| `moving` | moving | `Moving to <new TV>…` | `Still playing on <old TV> until <new TV> opens it.` |
| `paused` | stopped | `Paused on <TV>` | the server's message, or `Paused by another app. Nothing is streaming.` |
| `ended` (stopped while playing, or the stream finished) | stopped | `Stream ended` | `Nothing is playing from Beamos.` |
| `cancelled` (stopped while starting) | stopped | `Stopped` | `The cast was stopped.` |
| `failed` | failed | `Couldn't cast to <TV>` | the server's message |
| `failed`, `clients_not_applied` | failed | `Couldn't cast to <TV>` | the server's message, then `Try again in a moment, or turn off the list in Settings › Who can play streams.` (the same line follows a move that failed for this reason) |

The card is a polite live region, so a screen reader hears phase changes. The waiting counter
(`12 s`) sits outside the announced text so it is not read out every two seconds.

When the button that was just used disappears (Stop after the stream ends, Move once the move
starts), keyboard focus moves to the card's title rather than falling back to the top of the page.

**Keeping it current.** The page reads `GET /api/status` every 2 s while it is visible, stops
while the tab is hidden, and reads at once when it becomes visible again. A failed read keeps the
last good state on screen and adds the stale line, so the card never goes blank. Any `401`
returns to sign in. `Stop stream` sends the cast's `streamId` (or none) while a cast is starting,
otherwise the relay's `streamId`, so it stops only the stream the card is showing. It has no
confirmation: stopping is explicit and a new cast undoes it.

Pressing Stop in the first seconds of a cast can race the stream starting: the page asked to stop
"the cast with no stream yet" just as it got one, and the server refuses (`stream_changed`). The
page then reads the status once and, if the same cast now has a stream, stops that stream. It never
retries for any other stream, so it can only stop what the person asked to stop.

**Finding a moved TV.** When a cast's TV does not answer at its saved address, or another device has that address, the card's title reads `Looking for Living Room…` while the search runs, with the detail `It didn't answer at its usual address.` (a move adds ` Still playing on <old TV>.`). When the TV is found at its new address, the cast goes on. For a minute after that, the detail gains `Found Living Room at a new address.`. If the search finds nothing, the cast ends as it does for any unreachable TV.

**TV left on its AirPlay screen.** A Stop sends the Home key to the TV. A Roku refuses it until Network access is allowed on the TV (see the note in its add panel), so after a Stop the TV stays on its AirPlay screen. The page says so, once, in the card's detail after `Stream ended`, `Stopped` or `Couldn't cast to <TV>`: `<TV> stays on its AirPlay screen until you press Home on its remote.` It appears within a few seconds of the Stop, through the normal poll, and it does not show when another device's stream is running. *Why a sentence, not a button:* the page cannot press the Roku's remote, and the person has the remote in hand.

**Moving a cast.** `Change device` opens the device picker (below) in its move form: title
`Change device`, the line `The stream moves to the TV you choose. It keeps playing here until the
new TV opens it.`, and the TV that is playing marked `Playing now` with a check and not
choosable. Choosing another TV closes the picker and sends the move at once; the card shows
`Moving to <new TV>…`. While moving, the stop button stays: the stream is still running. If the
move fails, the card returns to `Playing on <old TV>` with the warning note, which stays until
the next move or cast. A move works between any two TVs, whatever their kind.

*Why the picker even with two TVs* (a card that went straight to `Move to Office`): a move
interrupts what is on the screen, so one more tap that shows both TVs, and which one is playing,
is cheap insurance against a mistaken tap; and one word, `Change device`, in one place for one
action is easier to learn than a label that changes with the number of TVs. *Why a dialog here, and not an inline list:* an inline list would be a row of buttons, fine for two or three
names; with up to 8 TVs and four kinds it needs the same list as everywhere else, and one
component used everywhere beats two.

*Rejected:* a toast for move or cast failures. Toasts vanish, and the person may be looking at
the TV when it appears. Errors live in the card until something replaces them.

## Choosing the TV: target control and device picker

**Target control.** Under the status card, a label `Cast to` and one wide button showing the
chosen TV: its kind icon, its name, its kind in words underneath (`Apple TV`, `Roku`, `Chromecast`, `Fire TV`),
and `Change` in accent text on the right. It opens the device picker. Its accessible name is
`Cast to Living Room, Apple TV. Change device`. When there is only one thing to choose it is hidden:
every Cast button already names it.

**This device** is the first entry, above the TVs, with a laptop icon and `Plays in this browser`. It is
not a TV: it is never in the TV list, `Change device` does not offer it, and it stays free while a TV plays, so
the two can play different things. With it chosen, the link form's button says `Play on this device`. It is the
target by itself only when there is no TV; Watch then says `Ready`, and how to add one. An older streaming
service cannot play it, and the entry is then absent. *Why first and not A to Z:* it is the one entry that is
always there and is not a name somebody gave.

**Device picker.** One modal dialog (`<dialog>` opened with `showModal()`), used for every TV
choice: the target before casting, from the target control or from an item a source shows, and moving a
cast. Inside: a title (`Cast to` or `Change device`), one line saying what choosing does, the TVs
as a listbox, and `Cancel`.

- Each option: kind icon, name (semibold, wraps; never truncated, so two long similar names stay
  apart), and the kind in words under it. The current TV has a soft accent background, a check
  mark and the words `Chosen` (or `Playing now` in the move form). Never colour alone.
- **Order: by name, A to Z, one list, not grouped by kind.** The person looks for "the bedroom
  one", a name they gave it; they rarely think "which of my Chromecasts". Grouping by kind would
  split one alphabetical scan into two and add headings for a property that is already on every
  row. Saved order (the order they were added) means nothing to anyone a month later. The same
  order is used in Settings, so a TV is in the same place on both screens.
- Choosing is one tap (or Enter/Space): the picker closes and focus returns to the control that
  opened it, whose label now names the new TV. Keyboard: focus starts on the current TV (in the
  move form, the first TV that can be chosen); Up, Down, Home and End move; Tab reaches `Cancel`;
  Escape or a tap on the dimmed backdrop closes without changing anything. `showModal()` makes
  the rest of the page inert, so focus stays inside.
- No reachability, busy or "on" indicators: the server does not know them until a cast checks
  the TV, and a guessed dot would be a lie.
- On a phone the dialog is centred, at most 26 rem wide with 16 px margins; eight TVs with long
  names fit at 360 × 800 without scrolling, and the list scrolls inside the dialog beyond that.

**Which TV is chosen at first:** the TV of the most recent cast in the status snapshot, if it is
still saved, otherwise the first saved TV. It keeps following the latest cast (so after a move
the next cast goes to where you are watching) until the person picks a TV themselves; from then
on their choice stays until they sign out or that TV is removed. The chosen TV is not written to storage.

*Why not a `Change device` button beside every Cast button:* every item in a list would then carry
two buttons, and the one choice they control is the same for all of them. One target control that
every Cast button follows, and every Cast button naming the TV, keeps the target visible and
never a surprise.

*Why not keep the segmented control:* it showed two TVs well; with eight it wraps into a block
of four rows that pushed the list below the fold, and it had no room for the kind.
*Why not a native `<select>`:* it cannot show the kind as an icon, and it renders differently on
every platform. *Why the accent is not used for the target control:* the accent stays reserved
for the one primary button; `Change` in accent text is the only hint that the control opens
something.

## The player

What plays on this device has its own card, `On this device`, first on a phone and above the tab's content on a laptop.
It is there only when there is something to show.

- **Controls** under the picture: position, Play/Pause, back 10 seconds, `Live` (a full dot at the live end, a ring and how far
  behind otherwise), mute, volume, picture in picture where the browser has it, full screen. In full screen they go
  away after 3 seconds without a touch. *Why under the picture and not over it:* nothing covers the video, and they never have
  to be found first.
- **Keys**, when the focus is in the player: Space plays and pauses, Left and Right move 10 seconds, Up and Down change the
  volume, M mutes, F is full screen.
- **Sound.** If the browser refuses to start with sound, it plays muted with one large button, `Turn on sound`.
- **Over.** The picture gives way to the reason: `The stream was stopped`, `The stream stopped` with the error, or `Stopped while
  this device was away`, with `Play again`.
- **Connection.** When nothing has loaded for 3 seconds the line under the controls says `Reconnecting…`, also when the server itself cannot be
  reached. The picture goes on with what it has.
- **Another browser plays something.** There is one such stream for the whole server. The card says `Playing on another device`, with
  `Watch here` and `Stop`. Starting something else asks first: `Something else is playing on another device`, with `Play this
  instead` and `Keep it`. *Why ask:* it ends what somebody else may be watching.
- **Leaving Watch** pauses it, unless it is in picture in picture. The server ends it 45 seconds after the last browser stops asking for
  video; a paused page keeps asking.
- **A browser that cannot play it** gets a sentence that names the oldest iPhone version that can (iOS 17.1), and nothing is started.
- After `Play again`, `Watch here` or `Play this instead` the focus is on Play/Pause. After `Stop watching` it is on the status title.

While both play, the status card is about the TV, and its button says `Stop on <TV>`.

## Stream link

The original path: a `Stream link` field (`type="url"`, help `A webpage or .m3u8 link. Links you
cast or save here are kept on the server and shown on every signed-in device.`), checked when the field is left or the form sent, and the primary button
`Cast to <TV>`. The page never clears the field while you are signed in. With a source, the
form is on the `Stream link` tab. Its button is the accent button at every width: a link you just typed is
the main use of that tab. `Save link` (secondary) beside it keeps the address without casting it.

While a cast is active, cast buttons stay visible but disabled with the reason under them:
`Wait for the current cast to finish, or stop it.`

**Saved and Recent.** Two cards under the form, so that a link used before needs no typing. Neither shows
while it is empty. Both use the rows of the TV list in Settings.

- **Saved**: links with a name, A to Z like every list of names here. Each row has `Cast`, `Rename` and
  `Remove`. Remove asks in the row, as for a TV: `Remove Film night? You will need the link to save it
  again.`, with `Remove` and `Keep`.
- **Recent**: the last 10 links cast from this tab, newest first. Each row shows the host (semibold) and the rest of the
  address in secondary text, with `Cast`, `Save` and `Remove`, and `Clear recent` sits beside the heading. Nothing asks
  first here: the list fills itself, and nobody chose to keep these. A cast from a plugin or the
  project API is not listed.
- A long host or address is cut in the middle (first 32 characters, last 15), because links from
  one site often differ only at the end. Names wrap and are never cut.
- **Naming** happens in place: `Name`, `Save` and `Cancel` replace the row's buttons, or `Save link` in the
  form. Focus goes to the field. Escape or `Cancel` puts it back. After a save, focus goes to the link's row in Saved.
- `Cast` in a row is the form's cast: same TV, same spinner, disabled during a cast. A refusal shows in the
  row. Row buttons are secondary, so the form keeps the one accent button. Each accessible name includes the link's
  name, for example `Cast Film night`.
- The lists are read when the tab opens and when the person comes back to the page, and every change answers
  with both lists. A row is not rebuilt while its link is the same, so a name being typed stays. If the read
  fails: `Couldn't load your links. Reload the page to try again.` A link that is already gone, because another
  device removed it, says `That link is no longer in the list.`
- Without a place to save (`canSave` is false) there are no lists, no `Save link` and no sentence about the server.

*Why the help says where links are kept:* an address can carry a token, and everyone who signs in sees the
lists. *Why not in the browser:* the phone and the laptop should show the same links.

## Settings

### TVs

A list, one row per TV, in name order (as in the device picker): name (semibold), then the kind
as an icon and words with the address, `Apple TV · 192.168.1.20`, `Roku · 192.168.1.50`, `Chromecast ·
192.168.1.30` or `Fire TV · 192.168.1.40`, in secondary text. Each row shows only the actions that apply: `Pair again` and
`Remove` for an Apple TV, a Roku or a Fire TV, `Remove` for a Chromecast (there is no pairing to redo). Visible, not
hidden behind a menu or hover, because touch has no hover and the list is short. An Apple TV, Roku or Fire TV that needs
pairing again shows `Needs pairing again before it can play. Choose Pair again.` in its row.

**Add TV** (the one entry point, under the list) opens a search panel, not a form. The panel is titled `Add TV`, and it searches the home networks as soon as it opens (see [Finding TVs](README.md#finding-tvs)). The person picks the TV they see in the results. Typing an address is only for a TV the search does not find: `Enter an address instead` opens the kind chooser as before, `What kind of TV?`, with its four choices and `Cancel`. Focus moves to the panel title when the panel opens. Escape or `Close` closes it and returns focus to `Add TV`.

*Why search first:* typing an address is the hard part. The search turns it into a pick, and the kind is known from the result, so the kind question is asked only when the search misses the TV. *Why the networks sit beside the results:* a missing TV is most often on another network, so the place to add one is where the missing TV would have appeared. *Why the tips sit under finished results:* a Fire TV with ADB Debugging off never appears in a search, so its tip must show whenever a result is missing.

**Search states.** The panel shows one of these, with this copy:

| State | What the person sees |
|---|---|
| No network known yet (no saved TV on a network Beamos can search, and none added) | `To look for TVs, Beamos needs to know your home network.` above the network form: field `Any address on the network` (help: `For example 192.168.1.20. Any device will do, such as this phone or computer: its Wi-Fi settings show its IP address.`) and `Search this network` (primary). `Cancel` and `Search again` are hidden. Focus moves to the field. |
| Searching | A spinner, and the status `Looking for TVs on your network. This can take 20 seconds.` Results appear as they are found. `Search again` and the network buttons are disabled. |
| Done, with results | `Found 1 TV you can add.` or `Found 2 TVs you can add.` (the count of results not yet saved), `No new TVs found.` when every result is saved, or `No TVs found.` when there are none. If the search stopped early, the status ends with ` The search stopped early, so some may be missing.` |
| Done, tips | Under the results: `Don’t see your TV?` and three steps, `Turn the TV on, then search again.`, `A Fire TV is only found with ADB Debugging turned on.` and `If the TV is on another network, add that network below.`, then `Set up a Fire TV`, which opens the Fire TV panel without a result. |
| Networks | `Networks searched`, one row per network. A saved TV's network reads `From your saved TVs` and cannot be removed. A network you added has `Remove`, labelled `Remove 192.168.1.0/24`. `Add a network` opens the form (field, `Search this network`, `Cancel`). Field errors: `Enter an IPv4 address like 192.168.1.20.`, or the server's `Use up to 4 home networks. Enter an address such as 192.168.1.20 or a range such as 192.168.1.0/24.` A failed removal shows its error under the list. |
| Start failed | `Couldn't start the search. Try again.` under the list. Without a connection: `Couldn't reach Beamos. Check your connection.` |

A result is a row with the kind icon, the name (semibold), and the kind in secondary text, `Apple TV`. A possible result reads `Possible Fire TV`, and it has an `Add` button. Only results with the same name and kind also show their address, `Possible Fire TV · 192.168.1.40`, because nothing else tells them apart. A TV that is already saved has `Added` in place of the button and is not a button. Rows are added as results arrive and never rebuilt, so focus stays where it is. The status is announced once when the search starts and once when it ends, never for each TV.

**Choosing a result** closes the search panel and opens that kind's own panel with the name filled in, and its main button focused: `Show PIN on TV` for an Apple TV or a Roku, `Add Chromecast` for a Chromecast, `Connect` for a Fire TV. A Fire TV from a result hides the ADB steps, because its port already answers. `Set up a Fire TV` shows them. *Why:* the result is the person's answer, so they confirm it and do not retype it.

**No address for a result.** The panel of a result has no address field; the address is sent with the form. *Why:* the person chose a TV by its name, and an address they never typed reads like a question they have to check. It stays in the TV list, where it is a detail. What would go on the address field goes under the buttons, without the address, and the focus goes to the main button:

| Problem | Text for a result |
|---|---|
| `tv_unreachable` | `The TV didn't answer. Check that it is on, then search again.` For a Fire TV: `The TV didn't answer. Check that it is on and that ADB Debugging is turned on, then search again.` |
| address already saved | `This TV is already saved as Bedroom.` |
| an address Beamos cannot use | `Beamos can't use this TV's address. Search again.` |
| any other `invalid_tv` | `Beamos couldn't add this TV. Check its name, or search again.` |

The Chromecast's progress line names the TV instead: `Connecting to Bedroom…`. The panel opened by hand has the empty address field. The texts in the sections below are for that case.

**Networks** are the networks of the saved TVs, which are always searched, and the ones the person adds; the search covers at most 4 networks in all. Adding a network starts a search at once, and removing one does not. There is no `Update address` button: a saved TV corrects its own address when a cast or a search finds its device (see [Saved TVs follow their address](README.md#saved-tvs-follow-their-address)).

**Apple TV** and **Roku** share one guided panel. The steps below are the Apple TV's; the Roku's follow the Fire TV section:

1. **Where is it?** Without a count, because the PINs are counted instead. Under the title: `Your Apple TV shows two PINs, one after
   the other. Enter both to finish.` Fields `Name` (`Living Room`, 1–40 characters) and `IP address` (help: `On
   the Apple TV: Settings › Network.`). Button `Show PIN on TV`. Errors from the server appear
   on the form: bad name or address, address already listed, 8 TVs already, TV unreachable,
   another pairing in progress.
2. **Enter the first PIN. PIN 1 of 2.** `Enter the 4-digit PIN shown on Living Room. A second one follows.` One field (`inputmode=numeric`,
   `autocomplete=one-time-code`, 4 characters), a countdown `Expires in 1:54` with a bar that
   shrinks over the 120 seconds, `Pair` (primary) and `Cancel`. A wrong-format PIN keeps the
   panel open with `Enter the 4 digits shown on the TV.`. If the TV refuses the PIN, the panel
   goes back to step 1 with `Living Room refused the PIN. Start again to get a new one.`. If it
   expires, the panel says `The PIN expired.` with `Start again`.
3. **Enter the second PIN. PIN 2 of 2.** `First PIN accepted.` in the success colour, then `Living Room now shows another PIN, for AirPlay. Enter it to finish.` The fields,
   countdown, buttons and errors are those of step 2. The panel moves on from step 2 without closing. This is
   the last step for an Apple TV.

On success the panel closes, the list shows the TV with a brief highlight, and a line under the
list says `Paired Living Room.` The Watch view's TV choice updates at once; no restart.

**Chromecast** is one step, `Add Chromecast`:

- `IP address` first (it is the only required field), with one line on where to find it: `In
  the Google Home app: open the device, then Settings › Device information.`
- `Name (optional)`, help `Leave it blank to use the name the TV already has.` The server reads
  the device's own name when this is blank.
- `Add Chromecast` (primary) and `Cancel`.

While the server connects (it gives up after at most 16 seconds: 10 to find the device and a few
more to read its name), the button shows its spinner and keeps
its label, the fields become read-only, `Cancel` is disabled, and a line under the buttons says
`Connecting to 192.168.1.30… This can take up to 20 seconds.` (a polite live region; 20 rather
than 16 leaves room for the network). *Why no cancel during the wait:* the server cannot be told
to stop, so a cancel would only hide a TV that then appears anyway; the wait is short enough to
sit out, and saying so up front keeps it
from feeling stuck. Errors appear inline, in plain words, next to the field they concern. The
server answers every `invalid_tv` with the same generic message, so the page works out which
field is wrong from the list it already holds (the Apple TV form uses the same rules):

| Server answer | Where | Text |
|---|---|---|
| bad format (checked before sending) | address | `Enter an IPv4 address like 192.168.1.30.` |
| `502 tv_unreachable` | address | `Nothing answered as a Chromecast at 192.168.1.30. Check the address, and that the TV is on and on the same network.` |
| `400 invalid_tv`, address already saved | address | `192.168.1.30 is already saved as Bedroom.` |
| `400 invalid_tv`, name already used | name | `Another TV is already called Bedroom. Choose another name.` |
| `400 invalid_tv`, loopback, link-local, multicast or broadcast address | address | `127.0.0.5 can't be a TV on your network. Check the address.` |
| `400 invalid_tv`, anything else | address | the server's message (`Check the TV name and address.`) |
| `409 tv_limit`, `503`, anything else | under the buttons | the server's message |
| network failure | under the buttons | `Couldn't reach Beamos. Check your connection.` |

On success the panel closes, the new TV is highlighted, `Added Bedroom.` shows under the list,
focus returns to `Add TV`, and the Watch view can cast to it at once.

*Why a panel in the page, not a dialog:* pairing takes a minute and involves looking at the TV;
a full panel with large fields is calmer on a phone than a dialog, and Back still works.
*Why a visible countdown:* the TV's PIN screen times out after two minutes and the server's
pairing with it; seeing the time left explains a later "expired" before it happens.

`Pair again` runs steps 2 and 3 for that TV (same countdown). When only the AirPlay PIN is missing, there is one PIN
and no count: `Enter the AirPlay PIN`, `Enter the 4-digit AirPlay PIN shown on Living Room.` For a Roku, `Pair again` opens its PIN step directly, without the step count. For a Fire TV, `Pair again` opens the approval step directly, without the step count. `Remove` turns the row into an
inline confirmation, `Remove Office? You will need to pair it again to cast to it.` (for a
Chromecast, `…add it again…`; a Roku and a Fire TV get the Apple TV wording) with `Remove` (danger) and `Keep`. No dialog: the confirmation
sits where the person tapped and names the TV. The server refuses to remove a TV that is in use
(`Stop the cast on Office first.`) or the last TV; with one TV, the row shows `The only TV can't
be removed.` instead of the button. Where an empty list is allowed (`BEAMOS_ALLOW_NO_TVS`), the last TV has the
button too. This device is then the target. Only with a streaming service too old for that does Watch say `Add your TV` and
where to do it, and `Cast` answer `Add a TV in Settings first.`

**Fire TV** is a two-step panel, `Add Fire TV`, in the style of the Apple TV panel. Its icon is the Amazon logo, and its kind is always written out beside it. The TV needs a setting turned on before it can be added, so step 1 explains that setting before it asks for any field:

1. **Step 1 of 2. Turn on ADB Debugging.** A line, `First, turn on ADB Debugging on the Fire TV`, then a numbered list: `Open Settings › My Fire TV › About.`, `Press Select on the device name about 7 times, until it says you are a developer.`, `Go back, open Developer Options and turn on ADB Debugging.` Then the warning note, `ADB Debugging gives Beamos full control of this Fire TV. Beamos only uses it to see whether the TV is in use, wake it, open its player and press Select or Home. Use it only on a home network you trust.` Then `Name` (`Living Room`, 1 to 40 characters) and `IP address` (help: `On the Fire TV: Settings › My Fire TV › About › Network.`), `Connect` (primary) and `Cancel`. A `502` for the address goes on the address field: `No Fire TV answered at 192.168.1.40. Check the address, that the TV is on, and that ADB Debugging is turned on.` Other errors appear under the buttons, as in the Chromecast form.
2. **Step 2 of 2. Approve on the TV.** The title is `Approve on the TV`, and the text `Living Room should now ask “Allow USB debugging?”.` Then the steps `Tick Always allow from this computer.` and `Choose Allow.`, and a help line that is there from the start: `No question on the TV? Turn ADB Debugging off and on again in Settings › My Fire TV › Developer Options, then start again.` *Why `should`:* Beamos knows that it asked, not that the question is on the screen. A countdown, `Waiting for the TV. 1:30 left`, with a bar that shrinks over the 90 seconds, and `Cancel`. The countdown reaches `0:00` and then says so, while the page keeps waiting for the server's final answer.

On success the panel closes, the list shows the TV highlighted, and `Paired Living Room.` shows under the list. The three refusals (`Nobody chose Allow on the TV in time. Start again. If the TV showed no question, first turn ADB Debugging off and on again in Settings › My Fire TV › Developer Options.`, `The TV refused the connection. Start again and choose Allow.`, and `The TV allowed Beamos only once. Start again and tick Always allow from this computer.`) return the panel to step 1 with the name and address kept, the message shown there, and focus on `Connect`. `Cancel` and Escape, in either step, close the panel and cancel the pending approval.

A Fire TV add that fails with `503 pairing_key_unavailable` shows the server's message, `Beamos couldn't read or save its pairing key. The problem is on the Beamos server, not the TV. Check its state directory, then try again.`, not a refusal from the TV.

*Why the note:* ADB Debugging is a setting for the whole TV, not for Beamos alone, and whoever holds the key can do more than Beamos does. The person should know what Beamos uses it for before turning it on, so the note sits above the fields and is read before the address is typed.

*Why a countdown and a cancel:* the TV waits 90 seconds for an answer, and the answer is given on the TV, not on the page. The countdown shows how long there is, so a later `Start again` is expected rather than a surprise. Unlike the Chromecast wait, `Cancel` is offered: the wait is long enough that the person may need to leave it to change the TV's settings, and cancelling stops the server's wait, so the panel does not sit on it.

**Roku** is a two-step panel, `Add Roku`, on the same panel as Apple TV, with the same fields, countdown and buttons. Its icon is the Roku name, in a box as wide as the other kind icons' so that the text beside them lines up, and its kind is always written out beside it. A Roku shows one PIN, and that PIN is the AirPlay PIN, so there is no second PIN step:

1. **Step 1 of 2. Where is it?** `Name` and `IP address` (help: `On the Roku: Settings › Network › About.`), `Show PIN on TV` and `Cancel`. Under the fields, a note: `Optional: to send the TV back to its home screen when a cast stops, allow Network access on it in Settings › System › Advanced system settings › Control by mobile apps.` A `tv_unreachable` answer goes on the address field: `No Roku answered at 192.168.1.50. Check the address and that the TV is on.` Other errors appear on the form, as for Apple TV.
2. **Step 2 of 2. Enter the PIN.** `Enter the 4-digit PIN shown on Living Room.` A wrong PIN, a refused PIN and an expired PIN behave as they do for Apple TV's PIN step: `Start again` goes back to step 1 with `Living Room refused the PIN. Start again to get a new one.`, and a repair shows the message in its row.

*Why the note and not a step:* AirPlay itself wakes the Roku, so a cast does not need Network access. Stop is different: it sends the Home key, which the TV refuses until Network access is allowed, so the TV stays on its AirPlay screen after a cast. The page cannot tell whether that setting is on, so it is a note, not a step. This effect of allowing Network access has not been tested on a real TV.

### Who can play streams

Off by default. What protects video when it is off is said first, in two sentences: `Every stream
has its own secret link, and only devices on your home network can open it. You can also limit
streams to your TVs and the devices you list here.` (The home-network part is the relay's
firewall, configured outside the page; this setting is the inner layer.)

- A two-way switch (a segmented control), legend `Allow`:
  `Any device` or `Only listed`. *Why not a checkbox:* the house has no checkbox style, and the
  two named outcomes say what each choice means without a sentence of help.
- With `Only listed`: `Always allowed`, the saved TVs by name with their addresses, read-only,
  and `Your saved TVs. Adding or removing a TV updates this.`; then `Other devices`, a text area,
  one address or range per line (`10.20.30.125`, `10.20.30.0/24`), up to 32. *Why a text area, not a
  list of rows with add and remove buttons:* these are a handful of addresses typed once; a text
  area is one field, pastes a list, and edits with the keyboard the person already knows.
- `Save` (primary) saves both the switch and the list. The list is kept when the switch is off,
  so switching back on restores it.
- Errors under the text area: a line that is not an IPv4 address or range, checked before sending
  (`“10.20.30.300” isn't an IPv4 address or range. Use a form like 10.20.30.125 or 10.20.30.0/24.`),
  more than 32 lines, and the server's `invalid_clients` message (loopback, link-local,
  multicast, duplicates). Network and other failures under `Save`.
- Saved: `Saved.` When the server saved it but could not tell the streaming service (`applied:
  false`), a warning note instead, which stays until the next save or visit: with the list on,
  `Saved, but the streaming service didn't answer, so the list isn't in force. Beamos won't
  start a cast until it can apply it.`; with it off, `Saved, but the streaming service didn't
  answer. Beamos tells it before the next cast.` Opening Settings while it is still not applied
  shows the same note starting `The streaming service hasn't been told this setting yet` instead,
  since nothing was just saved. A failed read of the setting shows `Couldn't
  load this setting. Reload the page to try again.` instead of a form with made-up values.

### Video buffer

One select, `Memory to use`: `Automatic`, then 64 MB and its doubles up to the most this server allows. *Why a select, not a
number field:* any value between two doubles makes no difference a person would notice, and every value offered is allowed.

- The line under it says about how long the chosen size lasts, and changes with the selection before anything is saved: `About 12
  minutes at the quality of the current stream.`, or `… for HD video at 6 Mbit/s, as nothing is playing to measure.` Automatic
  adds `Uses up to 256 MB.` At 30 minutes: `Beamos never keeps more than that.` Under 90 seconds: `An Apple TV can't pause with so
  little.`, because it refuses to.
- The introduction says what the size is for, that a Fire TV goes back to live after a longer pause, and that this device has a
  buffer of its own on top: the same size, at most 128 MB.
- Saved, saved but not told, and a failed read work as in Who can play streams. A saved size that this server no longer allows
  shows `This server no longer allows 1 GB. Choose another size.` An older streaming service, or no place to save, shows one
  sentence instead of the form.

### Password

Three fields, `Current password`, `New password` (help: `12 to 1024 characters.`) and `Repeat new
password`, and `Change password`. The repeat field exists because a typo in a new password
would lock the only user out. On success the fields clear and `Password changed. Other devices
were signed out.` shows under the button. Wrong current password, too many attempts, and a weak
new password show under the matching field.

### Account

`Sign out` (secondary).

### When settings cannot be saved

When the server has nowhere to store settings (`canSave` is false), a note at the top says so:
`This server has no place to save settings, so adding TVs, changing the password and limiting
who can play streams are turned off. Set BEAMOS_WEB_STATE_DIR for the controller and restart
it.` The TVs section still lists the TVs without actions, `Who can play streams` keeps its
explanation and adds `This server has no place to save settings, so this can't be turned on.`
instead of the switch, and Password is hidden. No disabled buttons that do nothing.

## Plugins

One view, `#/plugins`, with three parts: the list of plugins, a form to add one from a GitHub link, and a GitHub card for private plugins. The list and the form sit under the heading "Plugins".

**The list.** One row per plugin, with the plugin's title as its name (semibold) and its description under it. A meta line shows the repository and commit of an installed plugin, with a short commit id; a built-in plugin says it is part of the server's image and can't be removed here. Every row has a state line: an icon and "Working" in secondary text, or an icon and "Not working." with the error in the danger colour. State is always told by the icon and the words, never by colour alone. Installed plugins have `Check for update` and `Remove` (only when installing is set up on the server). Each button's accessible name includes the plugin's name. Remove asks inline, as Settings does, with the text "Remove Hello? What it adds to Beamos goes away at once." and the buttons Remove and Keep; Escape means Keep.

*Why inline and not a dialog:* the row is where the action happened, and the list is short. Dialogs are left out (see What was deliberately left out).

**Add a plugin.** A link field, `Check link`, and help that says what the link looks like. Checking downloads the plugin, which can take a minute, so the page says so while it works. A link Beamos cannot read is an error under the field. A private repository that Beamos can't see gets the sign-in or repository choice as a button, the one that fits the state.

**The review.** A successful check replaces the form with a review, headed "Install Hello?" or "Update Hello?". It shows the description, the repository, and the full commit id as a link to GitHub, wrapped so that it never widens the screen. An update also shows the short id of the commit it replaces. A warning says that a plugin is code with full access to Beamos, including the saved TVs, so install only code you trust. `Install` (or `Update`) and `Cancel` follow. When the plugin would replace one from a different repository, a second note says so.

*Why a review:* the person installs code they have not read. The review names the exact commit that gets installed, and that is the commit that was downloaded and checked. `Cancel` goes back to the form with the link kept. Focus returns to the link, or for an update to the row's button. The review is the only confirmation: being signed in is enough, and the password is not asked for. Focus goes to the heading when the review opens, so a stray Enter does not install.

**Results and reload.** After an install, update or removal the page reloads, and the result is shown once on the reloaded page with focus on the heading: "Installed Hello.", "Updated Hello.", "Removed Hello." or "Installed Hello, but it isn't working. See below." When something is playing, the review stays open and says so under its buttons. When an install fails for another reason, the message goes where the person started: under the link form, or on the plugin's row for an update.

*Why reload:* a script that a plugin added can't be unloaded from a page, so the page can only match what is installed after a reload. The result is carried across the reload and never shown twice.

**The GitHub card.** Shown only when sign-in is set up on the server. It has one of three states, one at a time:

- Signed out: a line saying the sign-in is only needed for private plugins and that Beamos gets read-only access to the repositories you choose, and `Sign in to GitHub`.
- Waiting: `Enter this code on GitHub`, the code in large type with a `Copy` button, `Open GitHub`, and a line with a spinner and the minutes left (rounded down, at least one). While the page is visible and the view is open, it checks again every 2 seconds, and at once when the person comes back to the tab from GitHub.
- Signed in: "Signed in as <login>", `Choose repositories` and `Sign out of GitHub`.

*Why three states:* the code is only useful for a few minutes, so the page shows one next step at a time.

## Sign in

Signing out (or the session expiring) clears everything the page holds: the stream link (it can
carry a token), the saved and recent links, the pairing fields, password fields, any plugin state, timers, and the next sign-in
starts on Watch. The id of the last Watch tab stays: it is a preference of this browser, not session data.
A tab's address also stays through sign-in, so a bookmark to a tab works when the session has ended.

A centred card on the plain background: the compact icon and the name, larger than in the header (see Type), `Password` field, `Sign in`. Errors under
the field: `Wrong password.`, `Too many attempts. Try again in 5 min.`

## Accessibility

- Everything works with the keyboard in the visual order. Focus is a 2 px accent outline with a
  2 px gap, shown for keyboard focus only (`:focus-visible`). A heading or line of text that a script
  focuses has no outline: it is not a control, and the next Tab shows where the focus is. Sticky headers leave room
  (`scroll-padding-top`) so a focused row is never hidden under one.
- Every control has a visible label or a precise accessible name.
- Live regions: the status card (polite), settings result lines, and the Chromecast `Connecting…` line.
  A plugin's live regions are described in its README.
- The device picker is a modal `<dialog>` with a `listbox`: options carry `aria-selected` (the
  current TV) and `aria-disabled` (the playing TV in the move form); arrow keys, Home and End move
  a roving focus; focus returns to the opener on close. The target control and every `Change
  device` button say `aria-haspopup="dialog"`. Lists themselves are not live: a long list read out
  would be noise.
- Touch targets are at least 44 px tall on every control.
- Text contrast is at least 4.5:1 in both themes (numbers below), UI boundaries 3:1.
- Works from 320 px wide up to wide laptops (content capped at 75 rem).
- `prefers-reduced-motion: reduce` turns off every animation listed below; spinners become a
  static ring.

## Tokens

CSS custom properties in `app.css`, light by default and dark through `prefers-color-scheme`.
`color-scheme: light dark` so form controls and scrollbars match.

### Colour

Neutrals do almost all the work; one teal accent marks the primary action, the chosen TV ring,
the selected tab and focus; status colours only mean status.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `#f5f6f8` | `#0b0e15` | Page |
| `--surface` | `#ffffff` | `#151a24` | Cards, rows |
| `--sunken` | `#eceef2` | `#06080d` | Inputs' track, segmented control track |
| `--text` | `#16191d` | `#eceef1` | Body text |
| `--text-2` | `#535b66` | `#a3abb6` | Secondary text |
| `--line` | `#dde1e6` | `#2a313d` | Dividers (decorative) |
| `--line-strong` | `#868e99` | `#6c7480` | Input and control borders (3:1) |
| `--accent` | `#1a7880` | `#53bdc6` | Primary button, focus, chosen ring, selected tab's bar |
| `--on-accent` | `#ffffff` | `#04191c` | Text on the primary button |
| `--success` | `#17793a` | `#4fcf7f` | Playing |
| `--warning` | `#8f5300` | `#f0b348` | Stale, stream elsewhere, move failed |
| `--danger` | `#bf1f2b` | `#ff7a7a` | Failed, offline, unavailable, destructive text |

*Why these:* the accent is Monolith Teal, the brand's primary colour (`brand/BRAND_GUIDELINES.md`). On the dark page and cards that exact teal has a contrast of only 3.7 and 3.4, so dark mode uses a lighter teal of the same hue; the logo keeps the exact brand colours in both modes. The dark page is Deep Navy, the brand background, with raised surfaces lighter than the page, so layers read without shadows. The text on the dark accent is dark. Teal is near the green for `Playing`, so a state is always told by its icon and words too, never by colour alone. *Rejected:* Laser Red and Sentinel Gold in the page. Red already means an error here and gold is close to the warning colour, so both stay inside the logo. Also rejected: the exact brand teal in dark mode (too little contrast), a brand colour per source (colour would then mean "source", competing with status), and red for primary buttons (red means danger here).

Measured contrast (WCAG ratio, 4.5 needed for text, 3 for control borders):

| Pair | Light | Dark |
|---|---|---|
| text on surface | 17.6 | 14.9 |
| text-2 on surface / on bg | 6.8 / 6.3 | 7.5 / 8.3 |
| text-2 on sunken | 5.9 | 8.6 |
| accent on surface | 5.2 | 7.8 |
| accent on bg | 4.8 | 8.7 |
| on-accent on accent | 5.2 | 8.1 |
| on-accent-danger on danger | 6.0 | 7.5 |
| success on surface | 5.4 | 8.7 |
| warning on surface | 6.1 | 9.3 |
| danger on surface | 6.0 | 6.9 |
| danger on bg | 5.6 | 7.6 |
| line-strong on surface (borders) | 3.3 | 3.6 |
| text on accent-soft (current TV in the picker, selected tab) | 15.5 | 11.4 |
| text-2 on accent-soft (its kind line) | 6.0 | 5.7 |
| accent on accent-soft (its check mark) | 4.5 | 6.0 |
| line-strong on bg (kind choice borders inside the add panel) | 3.0 | 4.0 |

Colour tokens for a plugin's own parts are listed in
that plugin's README.

### Type

Montserrat for headings and the name, Inter for everything else, as the brand guidelines ask. Both are served by Beamos itself as woff2 subsets (Latin, about 58 KB together), with their licence files beside them: the page makes no request to a font service, and the security policy allows fonts from its own origin only. Characters outside the subset fall back to the system font. Inter is used in two weights, 400 and 600; Montserrat in 700 for headings and 800 for the name, which is set in capitals with wide spacing. *Rejected:* the system font stack: fast, but it does not carry the brand.

| Token | Size / line height | Use |
|---|---|---|
| `--t-small` | 13 / 18 px | Group header labels, service line, freshness |
| `--t-meta` | 14 / 20 px | Secondary text, help, errors |
| `--t-body` | 16 / 24 px | Body, inputs (16 px stops iOS zooming into fields) |
| `--t-title` | 18 / 24 px | Status title, section headings |
| `--t-h1` | 20 / 28 px | Page title |
| `--t-mark` | 18 / 24 px | App name in the header (Montserrat 800) |
| `--t-mark-lg` | 24 / 32 px | App name on the sign-in card (Montserrat 800) |

Times use tabular figures so digits line up.

### Spacing, size and radius

Spacing on a 4 px grid: 4, 8, 12, 16, 24, 32, 48. Less space inside a group than between groups.
Controls are 44 px tall (touch), the primary button 48 px. Radius 6 px on controls, 10 px on cards
(a child is never rounder than its parent).

### Motion

Durations: `--fast` 120 ms (press, hover, colour), `--base` 200 ms (opening a row, progress),
easing `cubic-bezier(0.2, 0.8, 0.2, 1)` (quick start, soft landing) for things appearing and
`ease-in` at 120 ms for things leaving. Only `opacity` and `transform` animate, never layout.

| Animation | Duration | What it tells the person |
|---|---|---|
| Spinning ring (status icon, busy buttons, loading sources) | 0.9 s per turn, linear, until done | Work is in progress; the page has not frozen |
| Current progress step pulses (opacity 1 ↔ 0.55) | 1.6 s cycle | Which step is running right now |
| Progress step fills | 200 ms | The cast moved forward a step |
| PIN countdown bar shrinks | linear over the remaining time | How long the PIN is still valid |
| New or re-paired TV row highlight fades out | 1.5 s | Which row just changed |
| Button colour change | 120 ms | Press and hover feedback |

Not animated: switching views or tabs, filters changing the list, status text changes, and the device
picker opening and closing (it is used before most casts; it appears at once). These happen
often, and motion there would only slow the person down. Under `prefers-reduced-motion: reduce`
every animation above stops; spinners show a still ring and the countdown is text only.

A source's own animations are listed in its README.

## What was deliberately left out

- Toasts and dialogs: every result is shown where the action happened.
