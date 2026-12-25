# Producer guide

How to run a broadcast from the **Control** tab in LeagueCastAssist (LCA).

## Before the first show

1. Choose the role **Producer** (or **Both**) when LCA asks, or later in Settings → Interface. Casters do
   not see the Control tab and do not need to sign in.
2. Press **Sign in with Discord** and finish in the browser. You stay signed in.
3. What you can use depends on your roles in The Archives. If something is missing, ask an admin.

You can skip signing in. Music and the Telestrator work without it.

## Claim first

A claim means: "I am producing this channel now." While you hold it, nobody else can change what
you claimed.

1. Open **Control → Claim** and pick the **Twitch channel**.
2. Tick what you need, then press **Claim**.

| Tick | For |
|---|---|
| VoiceBots | lets the casters hear the teams' Discord voice, delayed to match the game |
| Overlay | what viewers can hover over on Twitch |
| AutoStream | a stream that runs by itself, without your OBS. Uses one node |
| Three-lane view | three players' screens side by side in your OBS. Uses three nodes |

- **Nodes** are the PCs that watch the match. LCA picks them for you.
- You get everything you ticked or nothing. If someone else holds one, LCA says who and on which
  channel.
- AutoStream and the three-lane view cannot run at the same time.
- To add or drop something later, change the ticks and press **Save changes**.
- Press **Release all** when you are done. Closing LCA releases it too. A stream that is running keeps
  running.

**If the connection drops**, LCA says *Connection to the hub lost, retrying*. You have 90 seconds. After
that the claim ends, LCA says why, and you claim again.

### The machines start and stop by themselves

The nodes and the stream server are off when nobody needs them. Your claim starts them, which takes a few
minutes, so **claim early**. A yellow bar at the bottom says *Starting up* until they are ready.

After an hour without a game or a stream, LCA asks whether you still use the nodes. Without an answer
within five minutes only the nodes are released; the rest of your claim stays.

## Share the match with your casters

Casters can follow the match in LCA without spectating it.

1. **You:** in **Telestrator** → *I'm producing*, press **Generate a code**, then **Join room**. Send the code
   to your casters. **Share the match with this room** is already ticked.
2. **You:** spectate the match as always. The line next to the tick says when casters see it.
3. **Casters:** type the code in **Telestrator** and press **Join room**. The match fills their **Match** tab.

**A caster who spectates too** sees their own game. **Sync clock with producer**, at the bottom of the Match
tab, moves their game to the moment yours shows. It needs a League setting
(`EnableReplayApi` in League's `game.cfg`). LCA asks once, when it opens, whether it may switch that on; the
answer can be changed in Settings → Interface. A spectator game that was already open has to be opened again. LCA never moves your own game, and shares nothing while you play in the match yourself.

## Let your casters draw on the stream

1. **You:** in **Telestrator** → *I'm producing*, copy the **OBS overlay** link into a Browser Source. Give it
   the width and height of your OBS canvas and let it cover the whole canvas, or drawings land in the wrong place.
2. **You:** share the same picture on Discord as OBS shows, with nothing cropped.
3. **Casters:** pop the Discord stream out into its own window, press **Start drawing** and pick that window.

Check it before the match: a caster draws a dot in each corner of the minimap. If the dots are off, they press
**Calibrate** and drag the blue box to the edges of the picture. **Auto** goes back.

## VoiceBots

Each team has its own bots. They listen to the team's voice channel and play it in the casters' channel.

1. Check **Listens to (team)** and **Plays in (casters)**. They can only be changed while the bots of that
   team are stopped.
2. Press **Start all**, or start one team.
3. Check that each team shows **LIVE** or **MUTED** as you expect. During a game, unmuting asks first.

### Set the delay

The voice has to match the spectator picture, and that delay is not always the same. With the spectator
game open on your PC:

1. In **Sync clocks**, type a time the live game is about to reach, such as `12:34`.
2. Press **Set delay from clocks** at the moment the live game reaches it.

LCA reads the spectator clock itself and sets the delay for both teams. Do not do this while the live game
is paused: wait until both games run again. LCA shows *Sync again* when the clocks no longer match. You can
also type the delay by hand and press **Set delay**. A new game clears the clocks, not the delay.

## Overlay

Claim the Overlay and leave LCA running on the PC that has the game open. It sends the game by itself. The
tab should say that the overlay server is **Receiving**.

If the game does not say who plays which role, the overlay keeps the order in which the game lists the
players, and the tab says so.

## AutoStream

One node joins a match by tournament code, watches it with the automatic camera, and streams it. You
need the AutoStream permission, which an admin gives on the Admin tab.

> **Start autostream goes live on Twitch at once.**

1. Claim **AutoStream**.
2. Enter the **Tournament code**, the **Games to stream**, and a **Stream title** if you want one.
3. Press **Start autostream**.
4. Fill in the team names, scores and best-of, then press **Show teams**. Do this again after every
   game. When teams change sides, press **Swap sides** first.

The scenes change by themselves. The draft is the exception: press its scene when it begins. Any other
scene you press stays until you press **Auto**.

If a series ends early, such as 2–0 in a best of three, press **Stop autostream**. It would otherwise
wait for the next game.

If the game on the node closes in the middle of a match, the stream shows the scene **Technical** while the
node tries to get back in. After ten minutes without success the stream ends.

## Three-lane view

Three nodes watch the same match, each following one player, and you get one picture for your OBS. The
nodes join through a **friend who plays in the match**. When you claim it, LCA opens this tab at the step
that comes next. With last time's players still friends of the nodes, that is **Join the match**.

1. **Players**: enter Riot IDs, one per line (`Name#TAG`), or press **Fill from game** when the match is
   open on your PC. One player is enough, but more is safer.
2. **Friends**: press **Send friend requests**. Do this well before the match: each player has to accept.
3. **Join the match**: press it once the match has started. The lobby must allow **all** spectators.
4. **Choose the players** for the three lanes.
5. **Start the picture**. Open the same match on your own PC as a spectator: LCA lines the three screens up
   with your game. If it says *Out of sync*, press **Sync now**.
6. **Add it to OBS**, only once: press **Copy OBS address** and add it as a Browser Source of 1920 × 1080.
   **Show me how** has pictures.

The picture has no sound; the game sound comes from your own spectator game. **Fine adjustment** shifts the
three screens a little if they are still early or late in OBS.

If OBS stays empty, refresh the browser source. If LCA says that the video does not reach OBS, a firewall
blocks UDP port 8189.

## Nodes

Shows how the nodes are. When one acts up, claim it and try its buttons from left to right:

| Button | What happens |
|---|---|
| **Restart helper** | the node's helper program restarts. A running game stays open |
| **Restart League** | the game on it closes, and League starts again |
| **Reboot node** | the game on it closes and Windows restarts. Takes some minutes |

A Vanguard error usually needs **Reboot node**.

## For admins

The **Admin** tab shows who may use what:

- **Who may do what in The Archives**: give a Discord role or a person a tier. *Viewer* only looks,
  *Producer* can claim and control, *Admin* can do everything. A person's own tier counts instead of
  their roles.
- **Extra permissions**: AutoStream and instant replays are given one by one to producers. Admins always
  have them.
- **Claimed now**: **Force release** takes a claim away from someone who left it open. Give a reason; it
  goes into the log.

Superadmins also see the testers of the test servers, and can keep the machines on for up to 24 hours.
Changes count after ten minutes at the latest.

## Not ready yet

Instant replays are still to come.
