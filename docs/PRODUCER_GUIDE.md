# Producer guide

How to run a broadcast from the **Control** tab in LeagueCastAssist (LCA).

## Before the first show

1. Choose the role **Producer** (or **Both**) when LCA asks, or later in Settings. Casters do not
   see the Control tab and do not need to sign in.
2. Press **Sign in with Discord** and finish in the browser. You stay signed in.
3. What you can use depends on your roles in The Archives. If something is missing, ask an admin.

You can skip signing in. Music and the Telestrator work without it.

## Claim first

A claim means: "I am producing this channel now." While you hold it, nobody else can change what
you claimed.

1. Open **Control → Claim** and pick the **Twitch channel**.
2. Tick what you need, then press **CLAIM**.

| Tick | For |
|---|---|
| VoiceBots | the voice relays of both teams |
| Overlay | the champion overlay viewers see on Twitch |
| AutoStream | a stream that runs by itself; also tick **one node** |
| Three-lane view | three players at once; also tick **three nodes** |

- You get everything you ticked or nothing. If someone else holds one, LCA says who and on which
  channel.
- AutoStream and the three-lane view cannot run at the same time.
- To add or drop something later, change the ticks and press **Update**.
- Press **RELEASE** when you are done. Closing LCA releases it too.

**If the connection drops**, a yellow bar says *Connection to the hub lost, retrying*. You have 90
seconds. After that the claim ends, a red bar says why, and you claim again. A running autostream or
relay does not stop because a claim ended.

## VoiceBots

Each team has its own relay, from its **Team channel** to its **Output channel**.

1. Check both channels. They can only be changed while that relay is stopped.
2. Press **Start all**, or **Start** on one team.
3. Check that each team shows **LIVE** or **MUTED** as you expect. During a game, **Unmute** asks
   first.

**Reset** throws away audio that is still waiting to be played.

### Set the delay

Team voice has to match the spectator picture, and the delay is not always the same. With the
spectator game open on your PC:

1. In **Sync clocks**, type a time the live game is about to reach, such as `12:34`.
2. Press **Send** at the moment the live game reaches it.

LCA reads the spectator clock itself and sets the delay for both relays. After a pause, wait until
both games run again. LCA shows *Sync again* when the clocks no longer match. You can also type the
delay by hand and press **Set delay**. A new game clears the clocks, not the delay.

## Overlay

Claim the Overlay and leave LCA running on the PC that has the game open. It sends the match by
itself. The tab should show **Publishing: On** and **Relay: Receiving**.

## AutoStream

One node joins a match by tournament code, watches it with the automatic camera, and streams it. You
need the AutoStream permission, which an admin gives.

> **Start autostream goes live on Twitch at once**, with the Starting scene.

1. Claim **AutoStream** and one node.
2. Enter the tournament **Code**, the **Node**, the number of **Maps**, and a title if you want one.
3. Press **Start autostream**.
4. Fill in the team names, score and best-of, then press **Show teams**. Do this again after every
   game. When teams change sides, press **Swap sides** first.

The scenes follow the match: Starting → Waiting → Game → Break, and Ending after the last map. The
draft is the exception: press **Draft** when it begins. It goes away by itself when champion select
starts. Any other scene you pick stays until you press **Auto**.

If a series ends early, such as 2–0 in a best of 3, press **Stop autostream**. It would otherwise
wait for the next game.

## Nodes

The nodes are the PCs that watch matches. For the three-lane view they join through a **friend who
plays in the match**.

- Enter the players' Riot IDs, one per line (`Name#TAG`), and press **Send friend requests**. Do this
  early: each player has to accept. One player per node is enough.
- The table shows who accepted.

### When a node acts up

Claim the node and try these in order:

| Button | What happens | Takes up to |
|---|---|---|
| **Restart agent** | A running game stays open | 1½ minutes |
| **Restart League** | The game on it closes | 4 minutes |
| **Reboot node** | The game closes and Windows restarts | 10 minutes |

A Vanguard error usually needs **Reboot node**.

## Not ready yet

The three-lane view page, the multiview page and instant replays are still being built.
