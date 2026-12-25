# Hall requests still answered with the generic zeroed reply

From `loginserver.log`. Each one gets "success + 32 zero bytes" today. Most are harmless,
but the panels behind them show empty or zero. `(14,14057)` is skipped entirely because a zeroed
reply crashes the client.

2026-11-04, offline: every reply layout below was read from Game.dll (see "Read from the client, not tried in game" in
PROTOCOL.md). All of them are safe with the zeroed reply (128 bytes); what is left is real data for them.

Next step for each: find the observer's `OnBegin` (`tools/handler.py <Game.dll> <Observer>`), read the
reply layout, and answer with real data.

## Character / progress
- [x] (13,13047) CS_CanFetchMoney: the reply's one u32 is read and dropped, nothing to do
- [x] (14,14004) CGS_CharacterQuickSuite and (14,14005) save: Robot Roof loadout presets, kept as the client's text
      and sent back. Real client 2026-11-04: two presets put in the database came back in the hall and the client
      parsed them (character +0xd8 list: id 1, robot 1311, name "Sniper"). The Robot Roof is the respawn screen in
      battle (dialog 108, CNewRobotRoofUI, Shortcut tab); there the list was empty and the tab showed 10 default
      slots, so the battle side gets them some other way (not read yet). Saving one in game needs a robot in the
      left slot, which needs robot items in the warehouse (see Equipping below). 2026-11-05, offline: the battle
      screen's LoadQuickSuite (0x105dd7f0) reads the same list (local character +0xd8), and the client asks 14004
      only from the CharacterOnline reply (0x10402510), so once per hall login. 2026-11-06: two causes. The Robot
      Roof calls LoadQuickSuite only when it opens through a station function (+0x1420) whose CanRespawn byte is
      set, i.e. using a Respawn Platform; the respawn screen after death has none, so it shows 10 default slots.
      And GS_Character_Set_BaseInfo (19,30040) copies a fresh character over your own, which emptied the list;
      it is no longer sent for your own character. Real client: with MW_PLATFORM=1 a Respawn Platform stands
      on the spawn point, E opens the Robot Roof and the Shortcut tab lists "Sniper" and "Rush". Still open:
      the platform's model does not show. Offline 2026-11-06: the maps' .reb files hold the real platforms as
      editor placeholders (HookEstablishment Esb_Base_RobotPlatform with EsbID and EsbCurNation 1 / 0x10 / 0x20,
      HookEsbTake Func_RobotPlatform_Receive with its use area and EsbProducePos). The client does not create
      them; setup_data.py now writes them to data/maps/<map>.stations (B01: 10, 1 per side + 8 of no side) and
      MW_MAP_STATIONS=1 shows them; each side uses its own, and players start at their side's first one.
      Real client 2026-11-06: E at the side's platform on B01 opens the Robot Roof; the base around it is the
      map's own scenery. In game 2026-11-09: dying, picking it on the death map and pressing the map's Respawn
      button respawns you inside the base at the platform; the client moves the dead robot there at once, so the
      pick now restarts the speed check. The platforms of no side: see Taking Respawn Platforms.
      In game 2026-11-09: the death dialog's Respawn button (9,40335) lists the side's Revive Locators (their own
      object type, FReviveLocator), not stations. We make none, so it sends an empty list and the player respawns
      after the delay. It is the "Respawn Set" (product 3216, item Logic_ReviveLocater 3216, Engineer robots
      only, one per robot): placed on the ground by its skill Skill_ReviveLocater 903216 (OnGround; the client's
      skill messages are (9,40010..40012) from Skill::Leading/Update), it becomes an FReviveLocator object
      (Logic_ReviveLocator_DEItem 10321601). Its text: friends may quick respawn beside it when a spawn truck
      is nearby. To add it we need: the skill messages, the FReviveLocator snapshot, and the answer to a quick
      relive that names one.
      Real client 2026-11-10: F12 suicide (9,40110) works (robot destroyed, a death, no kill, Respawn fine).
      Jumps (9,40102) shown to players near with (19,50102) work: a watching client called Robot::Jump on a
      bot's robot for each jump. Weapon put away / taken up (9,40105) is shown to the others with (19,50105) and
      a robot with its weapon put away can not fire, but with one weapon the client never sends a switch, so
      this is only seen once robots carry more weapons. Enemy reports (9,40137) go on the radar of the player's
      side with (19,50176), but nothing in this client calls Robot::ReportPoint, so it never sends one. Not
      done: the original's gun ban for a suicide without the Suicide plugin. tools/msgids.py lists every
      catalog 9 message the client builds; some are local client events, e.g. (9,40106) in Robot::Asphyxia
      goes through EventAttemper::AddEvent, not the network. (9,40133) is a hard landing (fall speed), maybe
      fall damage; ignored. Many of 40109..40181 (revive by others, equipment, booty) and
      40320..40327 (seats, vehicles) are not handled yet. (9,40314) and (9,40333) are
      taken and ignored; (9,40311) is not handled (no caller found).
      Offline 2026-11-06: Respawn sends (9,40310) (robot + weapons); the server answers ProduceRes (19,50312)
      and rebuilds the robot on the spot. Not tried in game: whether a different robot type looks right on the
      same object, and whether Relive on a living robot is fine. Death map, offline 2026-11-06: (9,40332) asks for
      respawn points, answered with (19,50331); clicking one sends (9,40331), answered with SelectRebornLoc
      (19,50330); the player respawns there (MW_PLATFORM only).
      Real client 2026-11-06: E only worked once the platform stood on the ground: its use area is a physics
      trigger, and at the drop-in height the robot fell out of it. The roof's warehouse asks (9,40312) for each
      product Type (1 body, 2 armor, 4 core, 8 weapon), answered with UpdateStock (19,50311); the roof builds
      each robot from body + armor + core, so robots go out as their parts. The list only redraws on a tab
      switch. Dragging a robot and a weapon into the slots and pressing Respawn works: the roof closes and the
      robot comes back with the weapon picked at full armor. Empty weapon slots come as -1. Death map: the
      client asks (9,40332) only once a minute; Select calls ChangeMapState(2). The icon did not show because
      MapInfo sent the big map's picture size as 0 x 0; with 512 x 512 / 1024 x 1024 the map (M) opens and the
      platform shows. The server now sends the points every 2 s while the player is dead. Clicking the icon
      marks it "Respawn Here"; the map's Respawn button sends (9,40331) and the respawn happens at the platform
      (button fired through Frida: the death dialog covered it in our window)
- [x] (14,14010) CG_Character_Get_Exploit
- [ ] (14,14034) UpdateRankUpgrade: asked by the own-corps (Troop) window. Waits for corps; the zeroed reply is an
      empty list
- [x] (14,14040) CGS_GetAllMilitaryRank
- [x] (14,14050) CGS_GetCharacterAllBattleFrontContribution and (14,14051): contribution = honor from kills on that
      front. Real client 2026-11-02: the Total Contribution column and Battle Joined show it; after one kill on Northern Front both show 10
- [x] (14,14054) CGS_CGSManager_CommandGradeTable, 2026-11-18, offline: asked once at hall login. Reply
      u32 n | n x (u8 grade | u32 Comm. Credits needed), kept at the client's manager +0x274. The Info window
      (CInfomationUI::UpdateBaseInfo) shows "Comm. Lvl" (character +0xbc) and "Comm. Credit" (+0xc0), both from
      (14,14010)'s last two fields, with a bar and "To lvl up needed %d Comm. Credits." when the level is below the
      table's length. 2026-11-20, offline: the bar is (C - row[L-1]) / (row[L] - row[L-1]), needed = row[L] - C, so
      L must be 1 or more once there is a table. The emulator's own rule: a squad leader earns one Comm. Credit for
      each enemy a member of the squad destroys (stat "command"); grades 1..10 at 0, 10, 30, 60, 100, 150, 250, 400,
      600, 1000 credits. Real client 2026-11-20 with 15 credits: Comm. Lvl 2, "To lvl up needed 15 Comm. Credits.",
      the bar a quarter full. Security review the same day (independent, of everything since 001571c): nothing
      exploitable; fixed that target robots and team mates also earned the leader credits. A team kill (both on
      the same side) now gives the killer nothing at all (no kill, honor, crystal or round progress), only an
      event log line; shots already do no damage to your own side, so this is a second guard
- [x] (14,14057) CGS_GetCharacterTodayMilitary
- [x] (14,14059) GetCharacterHelpLog: help events seen, "10100|10101|". 2026-11-20, offline (observer 0x106a3af0): at
      rank level 1 a log without 10100 makes the client
      add it and play the tutorial video, so it would play at every login. The emulator saves 10100 (texts "help")
      when it answers a character at rank level 1: the video plays once. Real client 2026-11-20: Game +0x2c8 is
      0x2776 at hall login and the client skips the video branch, so no video plays at login either way
- [ ] New player tips, 2026-12-25, offline: the reply's last byte turns on the client's own tips, a small window the
      first time something happens (first death, opening the shop, ...; texts in Language/HelpENG.xml, ids in
      docs/PROTOCOL.md), and (14,14060) saves which were seen. The older note that nothing sends 14060 was wrong: with
      the byte 0 the client never gets that far. Built (MW_HELP_TIPS=1, off by default; tools/test_chat.py). In
      game: do the tips show, do they get in the way in battle, does each come once. If fine, turn it on by default

## Medals / badges
- [x] (14,14007) CGS_UpdateMyMedal
- [x] (14,14019) CGS_UpdateAllMedalInfo
- [x] (14,14027) CGS_UpdateAllBadgeInfo
- [x] (14,14028) CGS_UpdateMyBadge (Info window reads u16 id | u8 grade | u32 progress)
- [x] (14,14003) CGS_GetCharacterLog (Event Log, paged)
- [x] (14,14056) CGS_GetCharacterMilitarySuccesses (Battle tab; u8 1 battlefield / 2 arena)

## Talents
- [x] (14,14042) CGS_UpdateTalentInfo
- [x] (14,14043) CGS_UpdateCharacterRemainTalentPoint
- [x] (14,14044) CGS_UpdateCharacterTalentPoint
- [x] (14,14058) CGS_CharacterLearnTalentCost
- [x] (14,14047) CGS_CharacterLearnTalent
- [x] Forget Talent, real client 2026-11-02: (14,14045) u32 character id, empty reply; points come back and the robots
      can be learned again. 14043 ends with u32 wait in MINUTES | u32 price (the confirm box shows the price, a second try
      shows "Last forget talent time is ..., you need to wait 23Hour58Mins")
- [x] Spawn as the last robot talent learned (parts from data/flyweights/Robot; verified Scout 1313 in game; MW_ROBOT=<fw> forces one)
- [x] Heavy robots (1301 Intercessor, 1201 RockStone, 1401/1402 Jaguar) crashed the client. 2026-11-06: their slot
      is on the body, not the armor (Robot::init adds both counts), so the server sent no slot at all. Now they get
      one, with a weapon made for the body (RobotTypeCanUse 2 and MatchBodyName, e.g. BearPaw 3302 for the
      Intercessor). Real client 2026-11-06: all three spawn and their shots reach the server (range 250, the
      heavy weapons'); the RockStone shows its two arm guns; the Intercessor died to a dummy and respawned.
      On by default (MW_HEAVY_ROBOTS=0 turns them off). Not tried: 1402, damage done by heavy weapons

## Corps / teams
- [x] Divisions (the client's Team, "Division" in English; "Troop" is the Corp), 2026-11-17, offline: read from
      Game.dll and made on the gate, kept in characters.db (divisions, division_members). Make one (15003), info
      (15023), members (13,13031), list of your nation's (15021), apply (15011), my application (15012), the leader's
      waiting list (15013) and agree / refuse (15015), withdraw (15014), confirm (15016), quit (15018), dismiss
      (15005), kick (15076), online count (15062), waiting count (15066), TeamChange push (21,21074). CharacterOnline's
      second u32 is the division id (0 = none): the hall's Division button opens the division window (0x7c) or the
      join / make window (0x79). Names checked like character names (6-16, short 2-4, no look-alikes, no staff
      words); making one costs 100 Crystal; the client's own error codes 15001..15069. tools/test_divisions.py.
      Real client 2026-11-17: make (the English client wants 6-16 and a short name of exactly 4, and says "Need to pay
      100 Crystals"), the division window with info, member list and "1/30", dismiss, and a restart all work. The
      client does not ask for its balance after making one, so the shown balance is 100 too high until the next
      refresh. Real client 2026-12-17, two clients: Bravo (Private) applied from the Join Division list and the leader's
      Application list showed it. Two layouts were wrong and are fixed: Approve / Reject (CWaitingJoinControl, sender
      0x106aab90) send (15,15015) u32 leader | u32 applicant | u32 1 agree, 2 refuse | str (empty), and the server had
      read byte 12 (the empty string) as the answer, so every Approve was a refusal ("Your application to join has
      been refused"); and the 15012 row has a u32 after the division name that the client skips
      (MyJoinTeamApplyObserver 0x103b9b60), so the state was read from the wrong place. After the fix Approve made
      Bravo a member, and its Division window then showed IronOwls with both members, "2/30". A Recruit (rank 0)
      has no Division button at all. Bravo's open window does not change when the leader approves (TeamChange is
      sent); it shows the division once opened again. Clicks with the real mouse stopped reaching the leader's
      client during this test (no events at all, even the close button); window-message clicks (wclick) worked.
      2026-12-22, offline: the client's senders of the other division requests (15003..15096 except 15023 and 15093, 13015, 13017,
      13031) and its readers of 15080, 15014, 15016 and 15076 agree with the server; kick's third u32 is the member
- [x] Division tag before nameplate names in battle, 2026-11-17, offline: the gate sends the division id with the
      character to the game server, base info (19,30040) carries it (-1 = none) and ranking rows too (0 = none); the
      client asks the gate (15,15023) for the short name. A change during a battle shows from the next one
      (tools/test_match.py checks the bytes). Real client 2026-12-17: Bravo saw "[IOWL]tester" in blue over the
      leader's robot on Training Ground. The other way was not seen: Bravo was never in the leader's view. 2026-12-22,
      from that run's log: two of the five admin gotos dropped Bravo through the ground, at the other three it
      was 50 degrees or more to the side of where the leader looked. A robot put at the very height of the ground
      probably starts inside it, so goto and the GM's /moveto now put it at least 1 higher and 2 above the map's
      ground (put_height), and the speed check's "put back" 1 higher (tools/test_match.py). Not tried in game since
- [x] Division invites, 2026-11-17, offline: the leader invites (15079), the player is asked at once (push 15085) or
      sees them in its list (15080), answers (15083), and the leader hears the answer (push 15086). Kept in memory for
      a day, at most 20 per player. tools/test_divisions.py. Real client 2026-11-18, two clients: the friend list's
      right-click menu offers "Invite to division." only when your own title (13,13018) is 2, 4 or 6, so the server
      now answers 13018 with the leader as C.O. (2). The invited player gets the "Divi.Invite" popup, Join adds them
      and the leader sees "<name> Officially joined the division!". The chat name menu has no invite entry. A Recruit
      (rank 0) member's Division button stays grey
- [x] Division Crystal, 2026-11-17, offline: members donate (15092, at least 100), see what they gave (15096), the
      leader buys 20 more member places (15093 prices, 15094), up to the client's 500. The amount given is kept per
      member (division_members.donated, added to older databases by itself). tools/test_divisions.py. Real client
      2026-11-17: donating works (balance and Account update). The "add members" button (control 6 of the division
      window, CTeamListUI::ClickAddBtn) is the Upgrade button: it shows "30 to 50 need 10000 crystal" from 15093
      and checks the division's Crystal itself ("Crystal is not enough to expand."), so 15094 with enough is untried
- [x] Division titles, 2026-11-18, offline: the leader appoints (13,13015) a D.C.O. (6), Personnel Officers (4) and
      Staff Officers (7), at most 1, 2 and 3 (the last three numbers of 15023, which turn the appoint buttons off when
      full; 0 turns them all off), one title per member; (13,13017) takes one away (the leader, or the officer itself);
      (13,13018) lists them. D.C.O. and Personnel Officers may invite (the friend list offers it to 2, 4, 6). Kept in
      division_members.title. tools/test_divisions.py. Real client 2026-11-18: the Division window's "Assign Officials"
      opens the appoint window with all three buttons on, but its name prompt (CTextInputUI, dialog 0x19) hides itself
      before it sends Ok, and CTeamAppointUI::TeamAppointEvent only acts while the prompt is visible, so this client
      never sends 13015 (Enter does not confirm either). Admins give titles instead (admin command `title`). The
      members list shows "Staff Officer"; the officer's row in the appoint window has a button (its label is the
      wrong text, "Unable to find the player.") that sends 13017, and the title goes. Not tried: the friend-list invite
      by a Personnel Officer
- [ ] Corps, 2026-11-18, offline (Game.dll). Most of it is cut from this client: the corps windows (enlist
      CHallInSoldier, CSelectCorpListUI, the hall corps panel CHallCorpInfoUI) are never created, and the battle
      tab frame MultiDlgFrame (Create, UpdateInBattle, UpdateInHall are never called) with its Commander tab
      (MFCommander: publish orders, bind the side's respawn point), squad and detachment tabs is dead too. So no
      player can join a corps or publish an order from the game's own windows. Still live:
      - (19,30020) UpdateNationLeader: u32 commander character id (-1 = none) | str name | u8, sets GroupManager
        +0x9c/+0xa0/+0xbc and raises (9,12101). Robot::updateHeading puts the commander icon over the robot whose
        character id it is
      - (19,30030) UpdateCorpCmd: str order. The client keeps it, writes "Country Command" + the order in chat and
        raises (9,10100) for the central info panel (CCentralInfoUI). The dead tab sent orders as (9,10023)
        f32 | str (its Ok handler, unlike the appoint window's, reads the prompt without the visible check)
      - (15,15022) corps name lookups (see below); the client asks for corps 0 at every hall login
      - Not read: detachments (19,30500..30522), impeach (19,30080/30081), group orders (19,30050..30053), the
        hall corps orders (21,21058/21061, 9,10120). Comm. Credits and command levels belong here too
      - Real client 2026-11-18: tester's !order hold the bridge showed "Commander: <order>" at the top left and
        "Country Command<order>" in big text in the middle (no space: orders are now sent with a leading space).
        No commander icon over tester's robot on Bravo's screen: Robot::updateHeading sets the commander flag
        only inside a block that runs when the robot's byte +0xaf is set (+0xad and +0xae open the same heading
        block). 2026-11-19, offline: no mov or lea in Game.dll touches Robot +0xac..+0xaf, so they are filled some
        other way (a bulk copy?); next step is a Frida write watch on a robot's +0xaf in game
      - Built 2026-11-18 (offline, tools/test_chat.py): each side's commander in a match is its player there longest
        (30020 to that side on join and when the commander leaves), and the commander's `!order <text>` in battle
        chat goes out as 30030 to the side (split servers: gate asks the game server, link message "order"). Not
        tried in game: the commander icon and the "Country Command" line
- [ ] Division flags (15,15070 UpdateTeamFlag / 15074 UpdateAllTeamFlag): read by GroupManager::UpdateTeamFlag and
      used only by OccupyIcon::Update (GetTeamFlagList), so they are the division banners on captured campaign
      points; they wait for the campaign map
- [ ] (15,15022) UpdateCorpInfo, 2026-11-18, offline: request u32 corps id, sent by GroupManager::GetCorpName /
      GetCorpInfo when the client has no name for that corps yet (hall map's held points, battlefield detail,
      corps select list, corps commands). Reply: str name | u32 | u8 | u8 | u8 (kept, CorpInfo +0x1c) | u8 | str |
      str | str | u32 | str | u32 | u32; only the name and that u8 are kept. Waits for corps (and the campaign
      map); the zeroed reply gives an empty name

## Battlefield / campaign
- [ ] (17,17079) BF_UpdateMyHeadQuarter / UpdateCorpBasement
- [ ] (17,17099) BF_UpdateCityLink
- [x] (17,17110) GetOpenedCampaignInfo

- [x] The lobby's battlefield pages, 2026-12-23, offline (docs/PROTOCOL.md; tools/test_login.py, test_match.py,
      test_failover.py). (17,17111): the name in the list of battles joined, which was blank. (17,17112): a battlefield's
      page, now with its battle time and campaign names. (18,18021): players per side, added up over all game servers,
      for "Army Force" and "Reward/Honor". The honor bonus for the smaller side shown there is really paid. In game:
      do the numbers and names show, and is the list of battles joined filled
- [x] Checked in Game.dll 2026-12-23, the generic reply is right for them: (18,18004) leaving the queue (there is none:
      a full match opens another; the reply closes the waiting window) and (24,24040) to (24,24045), the "connectors",
      an item kind older than the warehouse. The server sells none, so the client's lists are empty and nothing can be
      deleted from them

## Tasks / announcements / social
- [x] (20,20116) Task_GetHoldTask: asked once in the hall (body u32 0); answered with an empty list, there are no
      missions yet. The reply is u32 n | n x Mission snapshot (Mission::WriteSnapshot reads it)
- [ ] Daily missions, 2026-12-25, offline: the client shows missions the server pushes (20,20138 / 20139 / 20009, docs/PROTOCOL.md):
      lobby panel, "My Mission" window, "Today Mission" in the Record window. Built: three a day, the same for
      everyone (MISSIONS in loginserver.py), counted with the daily stats and paid in Crystal with the same save
      (MW_DAILY_MISSIONS=1, off by default; tools/test_login.py, test_db.py). In game: do the panel and the window
      show, does the panel empty as missions get done, does the Record window count them. If fine, on by default
- [x] The lobby's Battle Report (14,14057) counts today, 2026-12-25, offline: it showed totals of all time as "today"
- [x] (21,21047) UpdateAllAnnouncement
- [ ] (21,21048) CS_GetTaskServerAfficheList
- [x] (21,21069) CS_AckTradeRes: one u32, read and dropped
- [x] Friend and block lists, real client 2026-11-01: add, delete and block from the name menu (right click), lists come back
      after a server restart, blocked lines stop. Not known: what the list's state value means (the server sends 1 for online)

## Shop / items / money
- [x] Gifts, 2026-12-23, offline: the buy window can take another character's name (24,24021: the byte after the
      character id is a string, the receiver), which the server read as two u8, so every gift was refused. Now the
      giver pays and the item lands in the other's warehouse; both event logs say so and the receiver gets a line
      from Server when online. The giver needs a rank (new characters start with Crystal, throwaway ones would feed a
      main one), not to be blocked by the receiver, and the receiver at most 200 items (gift_error;
      tools/test_login.py). Not tried in game.
      2026-12-24, offline: gifts are for the shop's Credit goods only: those have a gift icon left of the buy icon
      (CGoodsListControl event 0x2711 -> CBuyGoodsUI::SetType 2; hidden when there is a Crystal price). The server now
      refuses to give Crystal goods (24006). The receiver's name must have 6 to 20 characters in this client, so
      someone called "Bravo" can not be given anything
- [x] Every hall request the server handles compared with what Game.dll sends, 2026-12-23, offline: tools/senders.py
      lists the fields of a request in order. Three were wrong: gifts (24,24021), local chat (21,21052: it starts with
      a list of nearby robots' owners, read as text before, so every line was dropped) and a message to the staff (21,21003,
      no handler: it went nowhere)
- [x] Question window, 2026-12-23, offline: the lobby's Service button and the battle chat box's GM button (its "Service
      tab") open dialog 0x81: ask the staff (21,21529), read the answers (21,21533), told of an answer (21,21535).
      Kept in characters.db (table questions, 30 per character); commands `asks` and `answer`, also on the web admin
      page. Five may wait per character, one every 10 s, the same reply with or without staff online, complaints
      about GMs for admins only, no staff names. (21,21003), the chat box's channel 7 (a shortcut key), goes in the
      same list (tools/test_login.py, test_chat.py, test_split.py). Not tried in game
- [x] Gift cards, 2026-12-23, offline: (24,24023), from the shop, warehouse and lobby. Codes are made with `card`, 80
      random bits, only the hash is kept (tables gift_cards, gift_card_uses), once per account, one try every 2 s; the
      use is saved before anything is given (tools/test_login.py). Not tried in game. The input box
      takes 30 characters (ours have 16 letters)
- [x] Currency exchange between players, 2026-12-23, offline: the Market window, all of catalog 36 (docs/PROTOCOL.md).
      Tables market_orders and market_trades. One order a side; trades at the price of the older order; a balance and
      its order change in one transaction. tools/test_login.py makes 1500 random orders and counts that no credit or
      Crystal is made or lost. Not tried in game. 2026-12-24, offline: it is the "Credit Trade" button of
      the Shopping Mall, visible in ENGDlgDatabase.xml; the curve's 2nd number is the amount, the 4th the price, as sent
- [ ] Requests Game.dll can send that have no handler (`senders.py <Game.dll> missing`), 79. They get the generic zeroed
      reply. Not known which ones the client's windows really send. By catalog:
      10: 10002; 11: 11100; 13: 13005 13010 13032 13039 13045 13047 13052; 14: 14034 14035 14036 14061;
      15: 15020 15022 15058 15061 15070 15074 15087 15088 15089 15091; 17: 17002 17006 17012 17068 17069 17075
      17078 17079 17081 17084 17086 17089 17092 17098 17099; 18: 18003 18004 18024 18025 18027; 20:
      20101 20102 20103 20104 20110 20111 20117; 21: 21048 21057 21058 21059 21060 21069 21073; 24:
      24001 24005 24040 24042 24043 24044 24045; 32: 32001 32002 32003 32004 32005 32006 32007 32016 32017
      32018 32019 32020 32023 32034 32035
      2026-12-25, offline: only these came in from the real client in all its sessions so far (server logs): 13039 13047
      14034 15022 15074 17079 17099 21048 21069 24040 24042. Many of the rest belong to windows this client never
      makes (no caller of their constructor): the old hall map, division info (dialog 0x22), structure and battlefield
      windows. The Training Center (18025, dialog 0x5e) is never shown. 13039, asked after making a division, is
      your own titles (u32 n | n x (u32 | u16 title | u8 kind | u8), character +0xc4, also at the end of CharacterOnline);
      in this client only the nameplate icon of title 1 (a corps rank) uses them, so the empty list is fine. The
      senders of catalog 20 (accept, give up, prolong a mission) and 32 (rooms) are in windows this client never makes
      (MFChiefTask, MFCorpsTask, CRoomListUI) or never shows (CSelfCorpUI), or in functions nobody calls
- [x] (24,24006) GS_UpdateItemInUse
- [x] (24,24008) GS_RequestAllGoodsFlyweight
- [x] (24,24010) GS_UpdateGoodsInSell
- [x] (24,24019) GS_UpdateCharacterMoney
- [x] (24,24020) GS_UpdateCharacterPoint
- [x] (24,24002) GS_UpdateItemFlyweight
- [x] (24,24009) GS_RequestGoodsFlyweight
- [x] (24,24021) GS_RequestBuyGoods
- [x] (24,24011) GS_RequestMyGoods
- [x] (24,24003) GS_RequestMyActivedGoods
- [x] (24,24015) GS_RequestActiveGoods
- [x] (24,24025) GS_RequestExpiredItem, 2026-11-05 offline: u32 character id | u8; reply u32 n | n x (u32 item id |
      u8). Answered with the activated items whose time ran out. Not tried in game. (24,24026) has an observer but no sender
- [x] (24,24028) GS_RequestSuiteInSelling (Package tab), 2026-11-05 offline: list read from Game.dll (CMarketUI::
      OnSuiteUpdated), buy (24,24029) u32 character id | u8 currency (1 Crystal) | u32 package id. The packages are the
      emulator's own (PACKAGES in loginserver.py); buying one puts each item in the warehouse. Real client 2026-11-05:
      the package id is the picture, GoodsPic_9000..9006 are gift boxes with the original names on them (9005/9006 are
      vehicle packages, not used yet); the tab lists them from the second time it is opened; Infantry Gear Package
      bought for 1000 Crystal, its four items showed in the Warehouse
- [ ] Equipping bought items (24006 in-use list, loadout). 2026-11-05, offline: (24,24007) GS_SetItemInUse read
      from Game.dll and answered: u32 character id | u32 item id | u32 slot, sent when an item is dropped in the
      hall Warehouse (slot 0 = dropped back on the list). The slot is saved with the item and 24006 sends it back.
      Not tried in game. 2026-11-06, offline: there are 10 slots (the Warehouse's 10 "Equipped PlugIn" cells, controls 17..26;
      CWareHouseUI::RefreshItemInUse puts slot i on control 16 + i); items saved past slot 10 count as not in
      use. Real client 2026-11-06: the Warehouse's PlugIn tab shows 10 cells; Viper dropped in cell 3 and Thunder
      in cell 10 were saved and came back after reopening it. Still open: whether the battle Robot Roof's
      warehouse lists in-use items. In battle the weapon in the lowest in-use slot is used (else the newest
      activated one)

## Ranking
- [x] Ranking window, real client 2026-11-02: Honor and Crystal tabs show names, rank and score; your own row is
      highlighted. Row = u32 character id | str name | u8 camp (0x10 green, 0x20 red, anything else nearly black) | u32 |
      str (not read) | u8 rank level | u32 score. The client numbers rows itself. My place is counted from 0 and only
      shows under the list past place 18 (2026-11-03, 28 characters: "My Ranking 26 tester 310" under the 20 rows).
      There is no paging: the window shows 20 rows and scrolling sends nothing
- [x] Camps are nations, real client 2026-11-04: the create request carries the side picked on the Choose Nation
      screen (0x10 Federal, 0x20 Alliance), kept in the "model" column. Rows send it as the camp byte; CharacterOnline
      sends it after the id, which turns your own name under My Ranking red (Alliance) and puts the Alliance emblem
      before your name in the hall. Characters made by older scripts have none, so their names are almost black; tools/loadtest.py now
      makes bots of both nations
- [x] Weapon tab, real client 2026-11-03: (15,15108) gives the buttons, u32 n | n x (u32 kind 1 Weapon / else
      Vehicle | u32 weapon id | str name); the ten shop weapons show. (15,15102) list has the Honor layout, request
      u8 period | u32 kind | u32 weapon | u32 first row | u32 rows; (15,15103) my place, u32 character id | u8 period |
      u32 kind | u32 weapon. The emulator had read the kind as the weapon (every list came back empty); fixed. Two
      Thunder kills showed as "tester 2" under Thunder
- [x] Vehicle tab, 2026-12-08: with MW_TEST_VEHICLE its buttons are the vehicles there (15108 kind 2, id = the
      vehicle flyweight, also its product: Cavy, Dark Wolf, Lancer, Falcon), and a kill made from any seat counts
      in stat "weapon<vehicle>" (per period too) instead of the robot's weapon. The kill feed (19,50151) then names
      the seat's gun flyweight. Real client: the tab showed Dark Wolf, Lancer, Falcon; a target robot killed from the
      Lancer gunner seat put "1 tester ... 1" under Lancer, Daily; the feed line showed a gun icon. The My Ranking
      line stayed empty, as it should: the client shows it only past place 18 (see above)

## Vehicles (not started; research 2026-11-20, offline)
- [ ] The client has a whole vehicle system. data/flyweights/Vehicle: 32 entries, classes FWheelVehicle (Cavy 4001,
      Jaguar_HeavyVehicle 402420, SpawnTruck 4024), FPedrailVehicle (tracked: Destroyer 4023, Mammoth 4017,
      SandStorm 4009, Thunderclap 4014, Wolf 4011), FSuspendVehicle (hover: EnergyCarrier 4004, Lancer 4012,
      SaberToothedTiger 4002, TigerShark 4018), FAircraftVehicle (Clarion 4019, CloudOwl 4007, Cyclone 4003,
      DeathWing 4010, Falcon 4008, Season 4015, Jaguar_FlyVehicle 402421), FNonControlledEstab (fixed guns 401412,
      401413), plus FMapHint / FAdvanceEstab helpers. Vehicles are establishments (ControlledEstab) with seats
      (Seat::RequestBoard / Board / UnBoard, driver and passenger controllers per kind).
- [ ] Messages (tools/eventmap.py): (19,50320) BoardRobot, (19,50321) UnBoardRobot, (19,50323) ChangeSeat,
      (19,50380) SyncSeatRotation, (19,50350) wheel / (19,50351) tracked / (19,50352) hover moves, (9,40358)
      CtlEsab heart move (P2P), (19,50390) VehicleProduce, (19,50311) stock (the Robot Roof's; VehicleStockUpdated
      listens too), (19,50800..50805) the waiting-vehicle depot (list, one vehicle, show, lock, password),
      (19,50452) transport auto move, (9,40111/40112) and (19,50111/50112) Robot_Board_Object, (9,40158) seat
      weapon change, (9,40201) password typed. Ordering is the Vehicle Roof (CVehicleRoofUI) at a vehicle depot
      (Func_VehicleReceive), like the Robot Roof. Not yet read: the request ids (Establishment::RequestBoard sends
      after a distance check, Game.dll 0x1028f8f0), the snapshot layouts (WriteSnapshot of each kind), and how
      aircraft move
- [ ] Order of work when started: show a parked vehicle (50001 with its flyweight), board / unboard it, drive
      it (its move message), then the depot and the Vehicle Roof; each step needs the real client
- [ ] Parked vehicle and getting in / out, 2026-11-20 offline (MW_TEST_VEHICLE=1, a Cavy 4001 per match): shown with
      50001 (owner 0, flyweight, id) and a WheelVehicle snapshot = ControlledEstab (Establishment with its seats, then
      u32 trans state | f32 | u32 | 4 x vec3) | u32 | u32 | u8 | vec3 (snapshots.wheel_vehicle). Seats are FSeat
      objects in the establishment's seat list, SeatPoint order (Cavy: driver 4001101, gunner 4001102): Seat
      snapshot i32 robot in it (-1 empty) | 3 x f32 | u32 n weapons x (fw | id | snapshot) | u32 | i32 skill fw (-1)
      | i32 linked establishment (-1) | u32 seat number. Seat::RequestBoard sends (9,40320) only for an empty seat
      whose RobotLimit fits the robot's type (a mask; Cavy seats 1); Seat::RequestUnBoard sends (9,40321); both
      carry the vehicle id and the seat after the f32 (read as its object id, or its number: to confirm in game).
      Answers: BoardRobot (19,50320) u32 robot | u32 vehicle | u32 seat -> the vehicle's ConfirmBoard;
      UnBoardRobot (19,50321) u32 robot | u32 vehicle | u32 seat | vec3 where the robot goes -> ConfirmUnBoard.
      The server checks alive, not seated, within 20 units, seat free; a player who dies or leaves gets out.
      To try in game: does the Cavy show, does E get in (and what the request carries), what the client sends
      while driving (MW_DEBUG=1 logs it), and whether getting out works
- [ ] Driving, 2026-11-20 offline: the driver's client runs the vehicle's physics and sends WheelVehicle::Move
      (9,40350) when its input changes: u32 vehicle | u32 | u32 | u8 | vec3 position | quat rotation | 3 x vec3
      (velocities), a sequenced reliable stream; with the input unchanged ControlledEstab::LocalMove sends the
      heartbeat (9,40357) on a timer: u32 vehicle | 48-byte orientation | 4 x vec3. Other clients take the same
      bodies as GS_Wheel_Move (19,50350, -> WheelVehicle::OnUpdateMoveStatus) and CtlEsabHeartMove (19,50363, ->
      SetCorrectPos / SetCorrectRotation). The server passes both on unchanged, only from the driver's seat, whole,
      finite and under 100000, at most 30 a second, and keeps the 40350 position as the vehicle's and its
      driver's. Tracked and hover send 40351 / 40352 (as 40350) and aircraft 40353 (u32 vehicle | 3 x u32 | vec3
      position | quat | vec3), read as 50351 / 50352 / 50353; each vehicle takes only its own kind's move.
      Snapshots after ControlledEstab: tracked as wheeled (u32 | u32 | u8 | vec3), hover u32 | u32 | u8 | 16 bytes,
      aircraft 3 x u32 (snapshots.vehicle). Test vehicles (MW_TEST_VEHICLE=cavy,wolf,lancer,falcon): Cavy 4001,
      Wolf 4011, Lancer 4012, Falcon 4008, seats by their flyweight ids (101 driver, 102 gunner): the client data
      does not pair seats with SeatPoint names, so passenger seats are left out. Everyone in a vehicle moves with it
      on the server. Changing seats: Establishment::RequestChangeSeat (9,40323) u32 vehicle | u32 seat wanted ->
      ChangeSeat (19,50323) u32 robot | u32 vehicle | u32 old seat | u32 new seat (ConfirmChangeSeat: leaves the
      old seat, boards the new); the seat must be free. Also seen, not done: (9,40322) SubmitTransform (trans
      state), (9,40325) seat weapon change, (9,40326) kick from a seat, (9,40327) set position / rotation. Not known: the two u32 and the u8 of a move (the input?), whether the
      48 bytes are 12 floats, and what 40358 (P2P heartbeat) is for
- [ ] Real client 2026-11-20 (two clients, MW_TEST_VEHICLE=cavy,wolf,lancer,falcon):
  - Works: all four show (parked in a row). Board key is G ("dovehicle" in System\InputConfig_*.ini; E is
    "use"), and needs: the robot's ground bit (0x80 of robot +0x19c), standing still (not 0x200), and a 5-unit ray
    from the eyes (NxPhysics::RayCast, Game.dll 0x1024d62d) hitting the vehicle's physics actor; then
    Establishment::RequestBoard lets in only a character whose nation (+0x30) equals the vehicle's (+0x6c) or a
    vehicle with -1. The emulator sent 0, which refused everyone: test vehicles now carry -1
    (snapshots.NO_NATION). Then (9,40320) arrived with u32 vehicle | u32 seat number 0, BoardRobot put the
    driver in (vehicle HUD: angle, speed, compass, 2500 armour, seat list), and the other client saw the
    driver's robot id as the Cavy's driver. G again sent (9,40321): out on foot beside it, driver -1 on the
    other client. While driving the client sends (9,40350) (81 B with the envelope) on input changes and the
    (9,40357) heartbeat every 2 s.
  - Not working: the Cavy does not move. W reaches it (ControlledEstab driver stage 0 -> 1 -> 9, physics vehicle
    +0xb4 = 9, +0xac brake 1 -> 0, control enable 1, impulse accel 1.0, not kinematic), and it falls and settles
    when lifted, but no push: the driver's own 40350 still had the parked position. Wheels not touching (the
    body sits on BodyPos?) or something the snapshot leaves out are the leads. F2 / F3 (prev / next seat) sent
    nothing, so 40323 is still untried.
  - Parked vehicles are simulated by every client: the Lancer (hover) drifted about 26 units and the Falcon
    (aircraft) fell through the ground (y -70 -> -200). The Cavy and Wolf stay put.
  - The ground bit: Robot::Land (callback Game.dll 0x10244680, on a controller move that hits ground) sets it,
    0x10240650 (a move that does not) clears it. In both clients it was on right after spawning, off 0.7 s
    later, and stayed off while walking on flat ground, so G mostly answers nothing. Not yet known whether
    this is how the client always behaves or something the emulator sends (own moves are not echoed back).
- [ ] Offline reading 2026-11-21 (tools/vehprobe.js logs all of it once a second, to run next time in the game):
  - Ground: NxPhysics::MoveController (Engine.dll 0x1015aef0) moves the robot by its velocity (robot +0x35c, y
    +0x360) and pulls it down (y -= 10 x dt, kept within -100..100) only when the controller's gravity (+4) is above
    0. Down contact calls OnEnterLand and sets y to -10, no down contact calls OnLeaveLand. The gravity is robot +0x17c
    = Robot::ComputerTotalMass (the parts' "Mass": Walker body 0, combat armor 100, core 50), given when the
    controller is made (loadResource, after WriteSystemPartSnapshot adds the parts; Revived makes one only if there
    is none and sets the ground bit). GS_Robot_Skill 50132 ends with SetVelocity, so it sets y to 0 (SetUpSpeed
    before it also writes +0x360). With gravity on, the robot should land again within a few frames. Since the bit
    stayed off, check the mass and the controller gravity in game.
  - Cavy: the raycast vehicle's push (Game.dll 0x101579f0) counts only wheels that touch the ground (wheel +0x90,
    from the physics contact report) and have HasForce (wheel +0xc4; the Cavy's back wheels have it). With none, the
    push is 0. The impulse is ImpluseForwardMin + (ImpluseForward - min) x accel. So the lead is the back wheels not
    touching: wheel Height 1.2, Size 0.8, fitted at y 1.2..1.6 above the vehicle's origin.
  - Seat keys: IEstabController::UpdateInput answers F1 / F2 / F3 only when the character's +0x108 has bit 0x200
    (no other code reads that bit). Only GS_Character_Set_BaseInfo (19,30040) writes +0x108; the emulator sends it 0,
    and never sends 30040 for the player's own character (it would wipe the loadout presets). Then it picks the
    previous / next free seat whose RobotLimit fits, and RequestChangeSeat sends (9,40323) u32 vehicle | u32 seat
    index. SEAT_FLAG in the probe sets the bit to try it. If that works, the bit has to come with the character some
    other way (or 30040 with the presets sent again).
- [ ] Real client 2026-12-04 (MW_TEST_VEHICLE=cavy), all three fixed:
  - Ground: the mass was fine (150, controller gravity 150). The body snapshot sent zeros after SystemPart, so
    MaxAngleClimb (RobotBody +0xd4 -> robot +0x324) was 0 and the slope limit cos 0 = 1: no ground counted as
    floor. Body, armor and core snapshots now carry their own fields from the flyweight (snapshots.body_stats /
    armor_stats / core_stats, loginserver PART_STATS). Robot +0x324 = 45, and the ground bit stayed on while walking.
  - Cavy: the snapshot's power block (u32 | u32 | u8 | Mass, ImpluseForward, ImpluseBackward) was zeros, so the
    push was 0 even with all four wheels touching. Now from the Vehicle flyweight (VEHICLE_POWER, wheeled and
    tracked only). G got in, W drove it about 40 units in 3 s.
  - Seat keys: with bit 0x200 set, F3 / F2 sent (9,40323) and the server moved the driver to seat 1 and back.
    30040 overwrites the whole character info of an existing character (Game.dll 0x1035fd8c), presets
    included, and the client asks for the presets (14,14004) only after CharacterOnline. A pushed 14004 on the game
    connection reaches no observer, and the gate connection does not take catalog 19.
  - Real client 2026-12-05: sending that 30040 on boarding emptied the presets for the rest of the session (back in
    the hall too: the client does not send CharacterOnline again). Answering the hall's 14004 again, unasked, with
    its token, reached nothing either (the client takes an answer only for a request it is waiting on). The info
    copy 30040 makes (Game.dll 0x10383d00) ends with the presets list; +0x108 lies past it and only 30040 writes it.
    So the seat keys stay off and the presets are kept: changing seats is getting out and in again (a second player
    still gets the gunner seat). Left: another way to the bit, the hover and aircraft snapshot tails.
  - Parked vehicles, real client 2026-12-05: the Lancer still drifted (about 0.13 units a second). Now every 2 s
    each vehicle with no driver gets CtlEsabHeartMove (19,50363): u32 vehicle | 3 x 3 rotation | position | 4 x vec3
    (velocities and momenta of its physics actor, sent as 0), where the last driver's heartbeat left it, else where
    it was put (loginserver.hold_parked). The Lancer then stayed within 0.1 of its place (it bobs 0.3 up and down)
    and the Falcon stood still instead of falling through the ground.
- [ ] Driving each kind, real client 2026-12-07 (MW_TEST_VEHICLE=wolf / lancer / falcon, one at a time):
  - Each seat has a door: the client lets G board only a free seat whose boarding point (the vehicle flyweight's
    list at FVehicle +0x234, turned with the vehicle) is within 1.5 across and 5 up of the robot, after a 5-unit
    ray from the eyes hits the vehicle and its speed is under the flyweight's +0x244 (Wolf 5) (Game.dll 0x1028f8f0).
    Doors: Cavy driver at its left side; Wolf driver (0, 1.5, -5.8) behind, gunner (4.5, 1.5, 0) right; Lancer
    (-2, 2, -6.5) and (2, 2, -6.5) behind; Falcon (4.5, 0, 3.8). Standing elsewhere G does nothing.
  - Wolf (tracked) and Lancer (hover) drive: about 32 and 53 units in 3 s of W.
  - Falcon (aircraft): boards, shows the flight HUD, W / E reach AircraftVehicle (+0x2a8 forward, +0x2b0 up) and
    LocalMove runs, but it does not move. Its physics (estab +0x2a0, vtable 0x107dfcd8, step 0x1014fa20 = slot 6)
    zeroes the input unless byte +0xa8 is set, and AircraftVehicle::Update clears that byte every frame while its
    model (AdapterActor estab +0x14c, Prefab at +0x464) has byte +0x134 set, which it had. Clearing both by hand
    still gave no motion, so something else holds it too. The 5 engine floats (+0x2b4: 7, 20, 5, 10, 10) are the
    flyweight's. Not known yet: what Prefab +0x134 is, and what else the aircraft step waits for.
    2026-12-10: Actor +0x134 is the Actor property "IsInWater" (registered by name in Actor::Initialize,
    Engine.dll 0x10053872, which sets it to 0; copied by Actor's copy and Clone; the adapter actor copies the
    prefab's at 0x10184f8b). No code in Engine.dll or Game.dll writes it by its offset, so something sets it
    through the property itself (by name). All vehicle .reb files store the same value. A fresh client on
    Training Ground had it set again (IsInWater 1, +0xa8 0, the Falcon did not move with W, E or S).
    Solved 2026-12-11 (real client, Frida): "Prefab" +0x464 is not the vehicle's model. Each frame the adapter
    casts a ray (NxPhysics::RayCast, Game.dll 0x10184f46) from 1000 above the vehicle down to it and keeps the
    map object it hits at +0x464, copying that object's IsInWater (and +0x1a5 / +0x1a6); nothing hit clears it.
    All three test vehicles had the same object: Atrain01.reb's "ATrain01_heliu" (a river), a flat plane at
    -48.5 over the whole map (x -404..1212, z -2560..2560), above Training Ground's floor (about -67), so
    anything parked on that floor is "in water" (the game's own ray cast over a 140 x 120 grid around the
    spawn hit it everywhere). Setting the plane's IsInWater and +0xa8 back by hand made it fly. The map data
    can not be changed, so aircraft can not take off on Training Ground. Mars Front (B01) has no such plane
    over its spawn (offline check of each battlefield's .reb): there all three vehicles read 0 and the Falcon
    flew with no help (real client 2026-12-11). Test aircraft on Mars Front.
  - Falcon again, real client 2026-12-08 (fresh client, new match): it flies. Prefab +0x134 was 0, so +0xa8 stayed
    on. W: about 65 units forward in 3 s; E + W climbs (82 -> 117), C comes down and lands (physics +0xb8 on), and
    E + W takes off again. So the earlier run's Prefab +0x134 came from that client's state (cause not known; that
    client had run a long time). How it works: AircraftVehicle::LocalMove (0x102b27f0) calls the physics step
    (slot 6, 0x1014fa20) with estab +0x2ac, +0x2a8 (keys: 1 forward, 2 back), +0x2b0 (1 up, 2 down) and "local
    driver"; on the ground (+0xb8, set from the wheels' contacts) the step zeroes throttle and speed. The 3 u32 at
    the start of the aircraft snapshot are those same three inputs (0x102b2f10), so zeros are right. The two
    states at estab +0x2d0 / +0x344 only switch the landing-gear animation.
  - Getting out in the air left the empty plane hanging there (held by hold_parked at the last driver's spot) while
    the pilot dropped to the ground. 2026-12-10, offline (tools/test_match.py): when the driver gets out more than 3
    above where the vehicle would stand, it is put on the map's ground under it (data/maps .hmd, at the height above
    the ground it was first put at) and leveled with its heading kept; not over a building, rock or bridge (the
    .walls in the way), nor on a map with no ground data. Real client 2026-12-10 (two clients): the Falcon would
    not fly (IsInWater, above), so a test wrapper parked it 20 up, tilted, and then ran the same code: both
    clients showed it come down to the ground level beside the Lancer (-47 -> -67), it stayed there 30 s, the
    tester boarded it at its turned door, and getting out on the ground left it where it was (MW_DEBUG=1 logs
    "left at ..., its ground height ...: stays"). Real client 2026-12-11, flying for real: on Training Ground
    (IsInWater cleared by hand) out at 10.4, put on the ground at -45.7; on Mars Front out at 160.1, put at
    82.0; both times the Falcon then stood on the ground beside the robot. G does not get out while the plane
    is moving fast: wait a few seconds after letting go of the keys. While flying, the pilot's client also
    sends (9,40380) (24 bytes, SyncSeatRotation's request). Passed on since 2026-12-11 (offline, from Game.dll):
    Seat::Update sends f32 | u32 vehicle | u32 seat number | vec3 aim (the seat's +0xb4) when the seat has
    turned enough or after a second; SyncSeatRotation (19,50380) takes the same 20 bytes (handler 0x1028e7b0 ->
    establishment vtable +0x9c, seat by its place in the list -> Seat::SyncSeatRotation, which only sets the
    seat's aim). The server passes it on to the others only for the seat the player is in, finite, at most every
    1/30 s. Real client 2026-12-11, two players on Training Ground, the Falcon flown with its river flag cleared
    by hand: the pilot's client sends 40380 once a second in flight (none while parked), aim always 0,0,0 (the
    Falcon's gun is fixed); the other client's 50380 handler and Seat::SyncSeatRotation ran about once a second
    with it, and the pilot got none back. Turret seat, real client 2026-12-14: tester in the Lancer's seat 1 (the
    gun), turned: its seat aim went from 0.013,0,0 to -0.190,0.835,0, and the other client's copy of that seat
    then held -0.187,0.835,0 both as the synced aim (+0x150) and as its own aim (+0xb4): the turret follows.
    2026-12-14, offline: the seat snapshot's 3 x f32 after the rider are that same synced aim (the client's
    reader, 0x102ac970, stores them at +0x150, as SyncSeatRotation does). The server now keeps each seat's last
    aim and sends it there, so a player who sees the vehicle later (joins, comes in range) has the gun where it
    is; it was always 0,0,0 before (tools/test_match.py). Real client 2026-12-16 (Lancer): tester turned the gun
    seat to -0.248,1,0 and got out; then a second player joined. Its copy of the empty seat had the synced aim
    -0.246,1,0 from the snapshot alone (no 40380 was sent after it joined), but its own aim (+0xb4) stayed 0 for
    as long as the seat was empty: an empty seat does not turn toward the synced aim (Seat::Update follows it
    only with someone in it). So the kept aim is a starting point for when someone sits in it; an empty turret
    still shows straight ahead to a late joiner (not looked at on screen), and the server has nothing else to send.
  - Test row height, 2026-12-11: Mars Front's spawn point is a drop height 3 above the ground, so the row (spawn
    + 2) hung 5 up in the air. Now each test vehicle stands 2 above the map's ground under it (the .hmd reads 1
    under where robots stand), and only without ground data at the spawn's height + 2. Real client: the Wolf,
    Lancer and Falcon stood on the ground on Mars Front.
  - Speed check for drivers, 2026-12-08 offline: a driver's moves and heartbeats may take the vehicle twice its
    flyweight's MaxVelocity a second (Cavy 22, Wolf 10, Lancer 20, Falcon 61; 100 if none), with 2 s of it banked;
    falling is free; MW_MOVE_CHECK=0 turns it off with the robots' check. A move past that is not passed on and
    does not move the riders; the driver gets CtlEsabHeartMove with where the server has the vehicle (at most
    every 0.5 s). Before, a driver's client could put the vehicle, and everyone in it, anywhere on the map
    (tools/test_match.py). Real client 2026-12-08 (wolf, lancer, falcon in one match, MW_PASSIVE_DUMMIES=1):
    driving each, nothing was dropped. With the Falcon's top speed set to 1 by a test wrapper (2 a second, 4
    banked), flying was dropped ("drove ... 4.1 / 6.9 / 10.1 with 4.0 allowed") and a few seconds later the
    plane was back where the server had it, so the driving client does take CtlEsabHeartMove.
    2026-12-10, offline: a heartbeat's 3 x 3 must be a rotation (rows of length 1 at right angles, not mirrored,
    0.05 slack), or it is dropped: before, a driver's client could send a stretched or flattened one, passed on to
    everyone's physics as it was and sent again every 2 s by hold_parked once the driver got out
    (tools/test_match.py). Not tried in the real client: if a real heartbeat were not a rotation, the vehicle would
    no longer be passed on (MW_DEBUG=1 logs "has no rotation: dropped"). Real client 2026-12-10: every
    heartbeat the Falcon sent (three boardings) passed; none was dropped.
  - Seat guns, 2026-12-08: the seat flyweights name only gun points, so the guns are paired by hand
    (loginserver.SEAT_WEAPONS, from data/flyweights/Vehicle/VehicleWeapon by the vehicle's id: Cavy and Wolf gunner,
    Lancer driver (Lancer_Gun) and gunner (MachineGun), Falcon pilot (gun and rockets)) and sent in the seat
    snapshot with ids after the seats'. A seat gun fires with the robots' (9,40122) / (9,40125), naming the gun's
    id; the server takes it only from that seat's player, with the gun's own fire rate and range (the robot's gun
    does not fire from a seat), and shows it to the others with (19,50122) and the gun's id (the client finds the
    gun by its id alone, EquipManager::GetSystemPart). Q in a seat with two guns sends (9,40325) u32 vehicle | u32
    seat | u32 gun index; the client keeps the old gun until ConfirmChangeEquip (19,50325) u32 vehicle | u32 seat
    | u32 gun index (handler 0x1028e890), sent to everyone; the seat snapshot's u32 +0x14 is the gun in use.
    Projectile guns also send (9,40149) from DamageManager (what the bullet hit, e.g. a parked vehicle, with the
    gun's flyweight and the shooter's vehicle); ignored, hits stay the server's.
    Real client 2026-12-08 (tester and Bravo, Training Ground 1): Lancer driver fires (range 375 = gun 300 x 1.25);
    Bravo saw the shots fly from the Lancer and burst where they landed, and nothing when it did not fire. Lancer
    and Wolf gunner seats (PassengerController, seat type 6): the turret turns and fires, the Wolf gun 4 shots of
    250 out of 1000. Falcon (Mars Front): Q switched from the gun to the rockets (HUD 14 of 16 after two). Once,
    Bravo in the Wolf gunner seat could neither turn nor fire (no 40122 sent), while the tester in the same seat
    could; not known why (that client's input?). Not done: ammo kept by the server; a seat gun's own damage (the
    data has none: VehicleWeaponBullet gives only DamageRange, so it hits like a Viper, 40).
  - Damage to vehicles, 2026-12-09: armor is the vehicle flyweight's MaxArmor (a container, data1: Cavy and Falcon
    650, Lancer 1850, Wolf 3000). A vehicle stops the client's shot ray (robots do not), so the shot lands on its
    side; the vehicle hit is the one nearest the landing point, within 7 of its middle (a Falcon side shot landed
    5.8 out). An empty vehicle can be hit by anyone, a crewed one only by the other side; the crew inside can not
    be shot. GS_Object_Armor (50005) is for robots only: vehicles take UpdateEstabArmor (19,50308) u32 vehicle |
    u32 n | n x f32 armor (handler 0x10293410 -> Establishment::UpdateArmor 0x1028d6e0). At zero, EstabStateChanged
    (19,50221) u32 vehicle | u8 state 3 (handler 0x1028e4c0: 1 -> vtable +0xb0, 2 -> +0xac, 3 -> +0xa8): it blows
    up and is gone. The crew die with it (kills for the shooter) and the shooter gets a "vehicles" stat (the Battle
    Report's vehicles destroyed). 20 s later the wreck is taken away (50002) and a new one with new ids is put where
    the first stood: sending the wreck state 1 showed it again, but G no longer got in.
    Real client 2026-12-09: the tester destroyed an empty Falcon (17 Viper hits; smoke, then gone) and a new one
    came back that G got into; with Bravo (Federal for the test) driving the Lancer, the tester's shots destroyed
    it, Bravo died with it ("tester -> Bravo" feed, K/D 1/0 and 0/1, +10 honor) and a new Lancer came 20 s later.
    Once, before the row was lifted (below), a shot at the Falcon's end next to the Lancer gave the Lancer. Real
    client 2026-12-10, after the lift: four bursts at the Falcon's engines and the Lancer's front, from both sides
    of the row, each hit the vehicle aimed at; a crewed Falcon showed the pilot's name over it and no robot outside
    to the other player; the Falcon that came back after Bravo destroyed it stood at the same height (-66.0) on
    both clients.
  - Sinking, 2026-12-10: the test row was put at the spawn point's height (a robot's feet, -69), but the ground
    under it climbs (-69.0 at the Wolf, -68.6 at the Lancer, -67.4 at the Falcon), so the Falcon started inside the
    ground and slowly sank out of sight (its physics middle -70.1, then -72.0; G found nothing). Getting out put the
    robot 1 above that middle, 3.5 under the ground, and it fell through the map. Now the row stands 2 higher and a
    player getting out is dropped from 3 above the vehicle, never lower than where it first stood. Real client
    2026-12-10: the row held still for a minute (Falcon middle -66.0, above the ground), the Falcon kept its height
    with the tester in it for 30 s, and getting out left the robot standing on the ground beside it (-67.5).
- [x] Request read in game 2026-11-03: u8 period (1 Total, 2 Monthly, 3 Weekly, 4 Daily) | u32 first row | u32 rows
      (20); Shooting (15100) has one more u8 in front. My place: u32 character id | u8 period. The u32 after the camp
      byte is a team id: anything but 0 makes the client ask UpdateTeamInfo (15,15023) once per row, so 0 is sent
- [x] Periods (real client 2026-11-03): honor, kills and crystal earned are also counted per day, week (from
      Monday) and month, server local time, in stats "<stat>_day" etc. next to "at_day" etc. A counter starts again
      when the next one is added in a new period. Daily, Weekly and Monthly list only characters who earned something
      in it; Crystal's Total stays the balance. In game: Daily Honor showed tester 20 and Daily Shooting tester 2
      after two kills. Shooting's request is u8 period | u8 1 | ...; the emulator had taken the 1 as the period, so
      Daily showed all-time kills; fixed (also its my-place request, u32 id | u8 period | u8 1)

## Other open items
- [x] Anti-addiction banner in the hall
- [x] "Waiting to enter arena." popup = GAMEENGINE_DATAUNNORMAL (bad reply data); gone once shop replies were real
- [x] Glyph before nameplate names in battle: a small bracket before "Target 1" in red or white. It was a "[]" team
      tag: the nameplate shows "[" + team short name + "]" for base info (19,30040) team id 0, whose name is empty.
      Base info now sends team id -1 (real client 2026-11-14: the tag went away)
- [x] Dummy misses aimed at the ground, fixed spawn point. Real client 2026-11-16: in third person (V) a dummy's
      miss draws its tracer down into the ground beside the tester; the tester spawns on the battlefield spawn
      (Mars Front 30, -60) and the next slot 5 along x (35, -60). (No damage to or from a dead robot:
      tools/test_match.py. Single-use, signed gate session keys: tools/test_split.py)
- [x] Other players' robots kept walking after the keys were let go, and did not walk the way the player looked
      (2026-11-14). The client sends its steer flags (stop too) unreliably, so a lost stop is now guessed when the
      robot stays put for half a second; a stop that fails the speed check still counts; turns (9,40101) are taken.
      Real client 2026-11-15: 40101 comes standing and walking, f32 0.3 | unit facing; the stop (40100 steer 0)
      came when W was let go. Real client 2026-11-16, watching a scripted player (scratchpad turnbot.py) with a
      Frida probe on Robot::doMove: a turn while standing turns it (robot +0x54..+0x64 is its forward axis); W then
      walks it the new way; a turn while walking bends its walk; with the stop left out it is shown standing about
      half a second after its reports stop, walks on when they move again, and a real stop stops it.
- [x] Two real clients on one PC, 2026-11-17 (tester and Bravo, Training Ground 1). Both log in and join one match
      with EnableP2P on or off: the earlier "second client never connected" was most likely a password nobody knew
      (the copy of testtest2 in the test saves now has test's). Seen from the tester's client (Frida on doMove)
      while Bravo was driven with tools/vinput.py: a turn while standing (Bravo's own 40101 went 90 -> -26
      degrees) and then W walked it at -26; the stop showed at once; a turn while walking bent its walk from -26 to
      -141 degrees, as Bravo's own facing; A strafed it to its left. Closing Bravo's client logged it out at once
      and its robot left the tester's list, no crash. Same side: shots do no harm (friendly fire is off). Bravo
      made Federal: the tester's shots hit (the client's aim ray stops at an enemy robot: aim distance 4.8) and
      killed Bravo twice; Bravo's death dialog read "tester [gun] Bravo", K/D 0/2. The Country chat tab reached the
      other side; fixed, it now reaches only the sender's side in its match (tools/test_chat.py), checked in game.
      vinput.py has down:/up: steps for holding keys across other steps (turn while walking)

## Security / robustness (2026-10-20, offline)
- [x] tools/fuzz_handlers.py: every gate handler survives random bodies (0 failures)
- [x] tools/fuzz_game.py: FDP layer + game dispatcher survive random datagrams/messages (0 failures)
- [x] tools/test_login.py: passwords (scrypt, accounts.json), auto-register switch MW_AUTO_REGISTER, 5 fails/min/IP throttle,
      account name check, nothing handled before login, 30 s auth timeout, 1024 TCP connection cap
- [x] Character create: needs login, max 4 per account, malformed name rejected instead of dropping the connection
- [x] Names, 2026-11-11 (tools/test_login.py): the name and account checks used re.match with "$", which also
      matches before a final newline, so "Alpha\n" and "bob\n" got through; now fullmatch. Character names may not
      be Server, GM, Admin and the like (a player called Server could whisper lines that look like the server's own
      notices), nor fullwidth or other look-alike forms (NFKC must not change them), nor mix ASCII letters with
      other scripts (a Cyrillic A, U+0410, in "Admin"). Names in one other script (Chinese) still work
- [x] Log lines, 2026-11-11 (tools/test_login.py): the login's machine hash went into the log as it came, so a
      newline in it wrote a line of the player's choosing. Now every log and admin.log line escapes control
      characters and the marks that turn text around; a newline only starts an indented line. The log file is
      UTF-8, and the console escapes what it can not show: before, a line with a Chinese name raised
      UnicodeEncodeError (cp1252) inside whatever handler was logging it
- [x] FDP: 512 session cap with 60 s idle expiry; UDP loop catches handler errors
- [x] Review 2026-11-15 (offline; tools/test_match.py, test_login.py). Server session ids counted up without end and
      go out as a u16: past 65535 every SYN-ACK raised, so nobody could join (one player re-SYNing with one ticket
      got there). Now random unused ids, and every packet must carry ours (the real client does: 2026-11-02 log),
      so a forged close or message from a player's address is dropped; a new session over an open one at most once
      a second. TCP: at most 16 connections per address (not 127.x), and a connection must log in within 30 s
      however it trickles bytes. New accounts: 5 per address per hour (each is a slow scrypt and a row); the hash
      runs outside the accounts lock. The login port only handles login (in ROLE all it took hall requests, which
      kicks and bans did not close). Money, credit and the battle report answer only for your own characters.
      Names: no blank-drawing letters (Hangul fillers), at least one letter or digit, no staff word among the
      parts split by digits and "_" (GM_Admin, Server1). Weapon switches at most every 0.25 s. 2026-11-16: a name
      that looks like a taken one is refused too (name_skeleton: Cyrillic and Greek look-alikes, 0 and 1 read as
      o and l, so "СОВА" for "COBA" or "A1pha" for "Alpha"); staff words are checked in that form as well.
      Real client 2026-11-15: login (nothing ignored on the login port), hall, and a battle join with a random
      session id (247): the client sent it on every packet and spawned
- [x] Game message flood (2026-11-05, offline): each game session gets 300 messages at once, then 150 a second;
      more are dropped, and after 3000 dropped the session is closed. A 40-bot load test drops nothing
- [x] Game sessions need a live battle ticket in the SYN (2026-11-05, offline): before, any made-up SYN opened a
      session, so one machine could fill all 512 and keep them alive. Also at most 16 sessions per address (not
      for 127.x, where tools/loadtest.py runs). tools/test_match.py; load test with 40 bots still joins all
- [x] Refusals use the client's own codes (Language/ErrorInfoENG.xml): 10001 bad login, 10002 locked, 2401x shop...
- [x] Shots are checked on the game server (2026-10-30, offline): the muzzle must be within 15 units of the robot, the
      target within the weapon's range (WP1Range + 25%), and pulling the trigger again cannot beat the fire rate.
      Real client, 2026-10-31: kills count, no false "shot from". WP1Range is in map units: a Viper shot at open sky
      aims exactly 200.0 away. Melee weapons have WP1Range 2, so MIN_RANGE keeps them able to hit (no melee weapon tried)
- [x] Shots through hills (2026-11-06, offline): Maps/<map>/Terrain01.hmd is u32 columns | u32 rows | f32 heights,
      one every 10 map units, centered on 0,0, rows along z (the client's terrain mesh tiles are the same heights,
      no flip; the training ground floor is -70 where robots stand at -69). setup_data.py copies them to data/maps.
      A shot (and a dummy picking a player) needs the line from the muzzle to the robot's middle to stay above the
      ground (2 units of slack, the lower of the two ways to cut each grid cell, 4 units at each end not checked,
      ends under the ground not checked). Not tried in game: does a fair shot over a hilltop ever get stopped
- [x] Shots through walls (2026-11-06, offline): the map's .reb lists its objects (name, world matrix, class,
      typed properties); PrefabInstance objects with CollidesRays on and GhostObject off are solid, and each one's
      ModelFilename has a PhysX cooked mesh (<model>.reb.240physx, found by file name: some maps name an older
      folder). setup_data.py builds data/maps/<map>.walls (each model's triangles once, a box tree per model, the
      placements); 594 placements on Mars Front, all 480 checked land inside their saved bounding boxes. A shot is
      tested against the placements near its line: about 0.04 ms. Not counted: animated objects (doors), the map's
      own meshes (<map>.reb_<object>.240physx: the sea plane, the outer box), trees without a mesh. Not tried in
      game: is a fair shot past a corner ever stopped
- [x] Aim bots spotted, not stopped (2026-11-06, offline): a far shot is a trigger pull aimed within 10 degrees of
      an enemy player more than 100 units away. After 30 in one match, 90% hits or more logs "[aim] ..." and the
      aim command (GM) marks the player. Nothing is done to them. Not tried in game: how often a good player hits
      far shots (if fair players get marked, raise AIM_WARN or AIM_FAR)
- [x] Speed check (2026-11-05, offline): position reports may cover 16 units a second with 40 saved up, falling is
      free; a faster move is not relayed and the robot is put back with GS_GMSetLocation (19,33000), at most every
      0.5 s. Reports in the 1.5 s after a spawn, respawn or goto are dropped quietly (they may be from before).
      MW_MOVE_CHECK=0 turns it off; tools/loadtest.py does, its bots send the time as their height. Real client
      2026-11-12: walking, strafing, backing up and jumps logged no "put back". Not tried: falling off something
      high, running (Shift does not run; running is a body skill). 2026-11-12: (19,33000) does move the robot
      (goto, below), so a put-back works. A goto high up lands on the ground at once, so it can not start a fall;
      falling is not counted by the check, so it can not cause a put-back
- [x] Batched saves: stats/log lines flushed every 5 s (atomic writes); purchases/talents/creates save at once
- [x] Request flood (2026-11-05, offline): each hall connection gets 120 requests at once, then 30 a second; more
      are dropped, and after 300 dropped the connection is closed (tools/test_login.py). Equipping and loadout
      presets now wait for the 5 s batch instead of a database write each, so moving items fast costs nothing
- [x] MW_DEBUG gates packet traces; AES and session keys never logged
- [x] MW_PUBLIC_IP sets the gate/game address sent to clients (was hardcoded 127.0.0.1)
- [x] server/README.md for people running the server

- [x] A robot that falls out of the map, 2026-12-22, offline: one that gets under the ground fell to about y -249 and
      stayed there until an admin moved it. Now one that dropped 20 within 1.5 s, is 10 or more under the map's ground
      and has no solid model below it (so not in a tunnel) is put back on the ground right above; if it falls again
      within 15 s, on its spawn point (fell_out; tools/test_match.py, with the heights of the real fall of 2026-12-17).
      Not in a vehicle, and only with map data (setup_data.py). Not tried in game

## Multiplayer (2026-10-21)
- [x] Battle ticket: QS_ApplyEnter reply's last u32 comes back as the first u32 of the FDP connect stream -> random single-use tickets map game connections to characters
- [x] Shared match per battlefield: players see each other (spawn, nameplate, health bar), shots relayed, PvP damage/kill feed/K/D/honor; verified with two clients
- [x] Players spawn 5 units apart (slot offset); MW_PASSIVE_DUMMIES=1 for PvP tests
- [x] Walking: robots had speed 0 -- GS_Robot_Skill (19,50132) u32 robot | f32 speed | f32 up speed | vec3 velocity now sent on spawn/respawn
- [x] Movement relay verified both ways with two clients (40100 steer flags + 40130 positions -> 50100)
- [x] Rounds (tools/test_match.py): a Mars Front round ends after MW_ROUND_SECONDS or MW_ROUND_KILLS player kills. Most
      player kills gets a win, and everyone gets the Record window (19,30150). Real client 2026-11-01: the timer ending, the
      warning and end messages (19,30250, big red text), the Record window, and back to the lobby after 20 s. Real client
      2026-11-03, two clients, MW_ROUND_KILLS=1: tester killing Bravo ended the round at once, both saw "tester won the
      round" and their own Record window, both went back to the hall, tester's win was saved, and Quick Enter then
      started a new match. Only kills on players count; target robot kills do not
- [x] Sides, real client 2026-11-04: GS_Character_Set_BaseInfo's first u32 after the name is the character's nation
      (+0x30), and the robot snapshot's u32 after the owner is the robot's (+0x6c). Robots of your own nation get a white
      name, others a red one. The client still sends shots at your own side, so the server ignores them (players only;
      target dummies have no nation and fight everyone). Kill feed lines carry both nations
- [x] Kill mode (MW_KILL_MODE=1), 2026-11-05 offline: arena logic 5, side scores (19,52001), countdown (19,49000),
      the side that reaches MW_ROUND_KILLS wins and all its players get a win (tools/test_match.py). Real client
      2026-11-05: the "Our Force" / "Enemy Force" bar and a timer show. Not yet seen: the scores counting up after a
      kill (needs two players on different sides), and the timer running (it showed 00:00 at the end of a round).
      2026-11-12, offline: (19,49000) is the only thing that sets that timer, and the server's body is right
      (time left | 0 | 0; the last f32 is how long it flashes). 00:00 is also what it shows once the time is up.
      Real client 2026-11-12, tester (Alliance) against a scripted Federal player: the timer counts down from
      the round length, each kill raised Our Force (the client set it to "2" after the second), and the third
      kill (MW_ROUND_KILLS=3) ended the round: "Alliance won with 3 kills" and the score window opened
- [x] Score table (20,20130), real client 2026-11-05: a Kill mode round ends with it in place of 30150 (neither
      clears the Record window). Under "Campaign": winner, then each side's kills; then the 20 s countdown and back
      to the lobby. Only arena logics register a 20130 observer, so other battles keep 30150. Catalog 20 game
      messages have no event envelope: with one, the row count read 0 and the countdown read the event key
- [x] Squads (the client's detachments), 2026-11-18, offline (Game.dll). The battle chat box's /a N, /e N and /L
      send (9,10401) / (9,10402) f32 | u8 and (9,10403) f32; the emulator makes, joins and leaves squads of a side
      in a match (tools/test_chat.py). The client keeps only its own detachment and its members: AddToDetachment
      with its own id adds a member, QuitDetachment (19,30501) u32 id | u32 character removes one. Never quit the
      player's own character: Robot::UpdateHUD reads the own detachment every frame without a null check. Members
      feed CSelfCorpUI (dialog 0x10, made at start) and the radar code; the squad radar marks come from the dead
      CMFDetachmentInfo window. Not tried in game: whether the client shows the members anywhere, and whether the
      battle box's Team tab opens. Leader: (19,30503) u32 id | u32 leader (0 = none) | str name; the client writes
      "%s become squadron commander!" itself; /l is (9,10404) f32 and gets told who leads. Not read: 30502,
      30504, 30506..30522 (member update, home zone, name, list, orders, impeach). /t N, 2026-11-19 offline:
      (9,10407) f32 | u8 N (RequestSetDetachmentTargetZone; the client reads a number and sends one byte, so /t -1
      is 255); the emulator lets the squad leader set it and sends every member UpdateDetachmentTargetZone (19,30505)
      u32 own detachment id | i32 zone (-1 = none; also to a new member, and -1 to one who leaves). The client then
      writes "Squadron team target battlefield change to %s!" with the zone's name (or "Squadron team target
      cancelled!") and Robot::UpdateHUD points at the zone's position. A zone it does not have shows nothing.
      Real client 2026-11-20: the client has NO zones of its own (its 255-slot table at LogicWorld +0xd0 was empty);
      they come from GS_Battle_Initialize (19,40050), the list the docs called "preload". The emulator now sends one
      zone per Respawn Platform ("Outpost N", "Federal/Alliance Base N", zone N = platform N) and refuses other
      numbers. On Mars Front /t 9 showed "...change to Alliance Base 9!" and a HUD arrow at the screen edge pointing
      toward it; /t -1 showed the cancel line and the arrow went. Not known: the zones' other fields
      Squad window, 2026-11-19 offline: CSelfCorpUI (dialog 0x10, made at start; its OnEvent is Game.dll 0x105f64b0)
      has the squad buttons: 214 Apply Leader (9,10404), 215 Resign (9,10409) f32, 216 Impeach (9,10408) f32, and
      211 opens the name prompt (dialog 0x19) for (9,10405) RequestSetDetachmentName. No code in Game.dll shows
      dialog 0x10 with a plain push. Later the same day: dialog 16 is "Division and Individual" in
      Scripts/ENGDlgDatabase.xml (Squadron Info: Name + Edit 211, Squadron Commander + Apply 214 / Quit 215 /
      Impeach 216, "Set Residence/Target Battle Area" 219, "Alter to other Squadron Team" 226). It is a page of the
      battle dialog, but CBGDialogUI::OnSelectTab (0x104c5a00) hides it on every tab and its tab 1 shows nothing, so
      this client never opens it: these buttons are dead code, and /a /e /L /l /t are the only squad controls.
      The emulator does Resign: the squad goes to the member in it longest, the old leader goes last, every client
      gets (19,30503). Not done: impeach (a vote: ImpeachDetachmentBegin (19,30520), answers (9,10420) bool from
      the invite box, result (19,30521)), the name (reply (19,30507) not read). Real client 2026-11-18 (tester and
      Bravo, Alliance, Training Ground 1): /a 3 works for a GM too (the GM byte does not take the / letters); the
      Server whispers and "tester become squadron commander!" show; Bravo's /e 3 added each to the other's
      detachment, no crash; tester's /L showed "Bravo become squadron commander!" on Bravo and "tester is no longer
      a squadron commander!" on tester. Nameplates do not change (a player's own reads "[Need Team]" above the
      name either way), and the battle chat box's Team tab stays greyed
- [x] Teams within a side, respawn point choice: done since (Kill mode, squads, the death map; see their own lines)
- [ ] Taking Respawn Platforms of no side, 2026-12-25, offline (MW_MAP_STATIONS=1; docs/PROTOCOL.md 9,40011 and 19,50210..50213;
      tools/test_match.py). Each platform belongs to a camp whose control computer can be cracked with B; setup_data.py
      now writes it to the .stations files (run it again). 10 s to take one, 20 s from the other side. Sides' own bases
      can not be taken. No reward yet: the client has "Our force occupied base, reward %d crystal", but two players
      swapping a camp could farm it. In game: is the computer shown and reachable (it may stand in the map's own copy),
      does B start the bar, does the bar end, does the platform open for the new side, does a jump stop it.
      Not shown yet: the flags (Esb_OccupyFlag_Simple)
- [x] Hit detection is generous (HIT_RADIUS 6 around the robot or the client's ray end point): shots at the ground next to a player count.
      2026-11-04, offline: nothing past where the shot landed (plus HIT_RADIUS) is hit any more, so a shot into a wall or
      the ground in front of a robot misses. A shot at open sky lands at exactly WP1Range and still reaches the whole
      range. Real client 2026-11-04: shots at a dummy still hit; the client's ray goes through robots (it landed 61.5
      away behind one); a shot at a standing dummy's shoulder passed 2.2 from its center. Shots are now also checked
      against where a robot was over the last 1.5 s (clients draw walking robots up to 9 units behind). With that the
      radius could come down to about 3. 2026-11-05, offline: now a capsule, radius 3 around a vertical line from
      0.5 to 4.5 above the robot's position (was a sphere of 6 around 2.5). Shoulder, head and feet shots hit; 4 to
      the side, over the head, or into the ground beside a robot miss (tools/test_match.py). Real client
      2026-11-12 (MW_DEBUG=1 logs how far each shot passes): from 6 units, shots passing up to 3.4 from the center
      hit and 4.1 or more to the side or over the head miss. A shot into the ground 3 units in front of the feet
      still hit, because 3 units past the landing point were allowed; now nothing past it counts (shot_reach), and
      in game that shot misses while shots at the feet, or 2 units in front of them, still hit. 2026-11-13, real
      client: a dummy standing next to the shooter took shots aimed at a player 12 units away (dummies were checked
      first, and the 3-unit radius reached the muzzle). Now a robot whose middle is behind the muzzle is never hit,
      a robot the shot goes through (within HIT_BODY, 1 unit) stops it, nearest first, and otherwise the robot the
      shot passed closest to takes it. In game the same shot then hit the player
- [x] Test tooling: tools/vinput.py drives a client's DirectInput keyboard/mouse (even minimized); tools/quickenter.js presses Quick Enter; MW_FORCE_BF=1 sends every Quick Enter to one battlefield. The client saves LastAccount after login, so set Welkin4591.ini right before each launch.

## Admin / moderation (2026-10-29, tested offline)
- [x] Kick: closes the player's gate connection and game session, and takes their robot out of the match
- [x] Ban / timed ban per account (bans.json): refused with the client's own texts -- 12001 "Account has been
      locked, please contact GM." (permanent), 12011 "Account being punished, ..." (timed). Checked after the
      password, so a ban never tells strangers that an account exists
- [x] IP and network ban (1.2.3.4, 1.2.3.0/24): 10003 "IP is locked, please contact GM." at login; gate and game
      connections from it are dropped
- [x] Reason, who banned, expiry; unban; ban list
- [x] Server console (type commands in the server window) and tools/admin.py (127.0.0.1 only, needs admin.key)
- [x] Every admin command goes to admin.log
- [x] Roles per account (player / gm / admin, stored in accounts.json); nothing uses them yet
- [x] A second login of the same account closes the first one
- [x] GM commands in chat (2026-10-31, offline): a line starting with ! runs on the login server, where the roles are.
      GM: who, matches, aim, kick, ban, unban, bans. Admin also: ipban, unipban, role, backup. Replies come as private lines
- [x] Chat, real client 2026-11-01: gate pushes show. The hall's Lobby tab sends (21,21513) and shows as [Broadcast]. The
      client allows one Lobby line or whisper about every 60 s, and shows no message when a line is held back. Hall whispers
      are (21,21051), not 21032. The battle box's Country tab is (21,21004): u16 5 | str, shown from (21,21204), and the
      client does not show its own line. Country reaches the player's side in its match: game servers report joins and leaves to the
      gate, because shown lines go out on the gate. (21,21211) did not show in the battle box
- [x] Division chat, real client 2026-11-17: the hall's Division Channel sends (21,21004) u16 2 | str; the emulator
      sends (21,21201) to the online members of the sender's division, the sender too (the client does not show its own
      line). It shows labelled CHATMESSAGEUI_TEAM, "[Team]" in English. Seen in game for every type: 21201 [Team] green,
      21202 [Division] cyan (CHATMESSAGEUI_GROUP: the battle squad, mistranslated), 21203 and 21204 no label, 21212
      [GM], 21514 [Broadcast]; 21200 and 21211 did not show in the hall. Hall chat Enter needs DirectInput too
      (tools/vinput.py enter:0.2)
- [x] Battle squad (Group) chat and the battle box's Team / Division tabs: they stay greyed without a squad.
      Real client 2026-11-18: the battle box's tabs are Country, Team (greyed), Division, Whisper, Service; there
      is no squad tab, and a line on the Division tab is never sent (no group), even in a squad. So the squad chat
      below can not be reached from this client. (9,10108) f32 comes every 5 s in battle: it is
      GroupManager::RequestCorpGroupInfo from BigMapState::Tick (reply not known; (19,30056) UpdateAllGroupInfo
      is the likely one: u32 groups | (5 x u32 | u8 | 2 x u32 | u32 members | (u32 | str name | u8 | 5 x u32))).
      2026-11-19, offline: the client's battle groups (GroupManager's Group, the "Division" tab = CHATINPUTUI_GROUP)
      are a separate system that is live: CGroupMemberUI and CGroupQuickCallUI are made at start, and the group
      list CCorpGroupList (join/leave buttons -> RequestJoinGroup / RequestLeaveGroup) sits in CSelfCorpUI
      (dialog 0x10). A character's group id is its +0xe8 (base info 30040's u32 there, GS_OtherPlayerGroupStateChange
      (19,30057) u32 character | u32 group); AddToGroup (19,50400) u32 group | u32 character | str name | u32 | u32 |
      u8 | u32 | u8 adds a member and sets its +0xe8; RemovedFromGroup (19,50401) u32 group | u32 character;
      DismissGroup (19,50404) u32 group. Group chat is (21,21063) u32 n | n x u32 member | str text, sent with the
      group from the local character's +0xe8, shown from (21,21202). The emulator now makes each squad a client
      group (id side * 100 + number) and sends (21,21063) lines to the squad. Real client 2026-11-19 (tester and
      Bravo in squad 3): each client writes its own "[Team] <name>: Join Team" for every member, a member list shows
      at the top left (it lists Bravo, not the leader tester, on both), a green marker shows on screen, and the battle
      box's Team tab is no longer greyed. Squad chat works: the Team tab sends (21,21063) and the line shows as
      "[Division] Bravo: team hi" (cyan) on both. The Division tab is the division channel: (21,21004) u16 2,
      shown as "[Team]" (the client's English labels are swapped). Earlier "the Division tab sends nothing" was
      wrong: clicking a tab takes the focus from the input line, so typed text went nowhere; click the input line
      (pm.ps1 470 792) after the tab. The client also sends (9,40502) u32 and (9,20001) 12 bytes in battle.
      2026-11-19, offline: (9,40502) is f32 only, GroupManager::RequestUpdateGroupData from CGroupMemberUI::Tick
      (the member list) on a timer. Its answer is UpdateGroupMemberInfo (19,50410): u32 group | u32 n |
      n x (u32 character | f32 (kept at member +0x38) | u32 (+0x3c) | vec3 (+0x2c)) -> Group::UpdateMemberInfo, then
      (9,40500). 2026-11-20, offline: answered with each member's position (the list's distance and the radar use it
      when the member's robot is missing, as while dead); +0x38 / +0x3c are read by nothing found (sent as 0). Real
      client 2026-11-20 (two clients, squad 3): 40502 comes about every 5 s and the answer is processed; 42.5 / 7 in
      the unknown fields changed nothing on screen; the member list ("0 Bravo") looked the same with members dead.
      (9,20001) is not built by a catalog 9 push in Game.dll (only CVideoTutorialManager uses the number) T did not open a window (Bravo's view went to a 4X scope instead)
      2026-11-18, offline: squad lines show from (21,21203) as "[Squadron Team]"; the emulator sends a squad's
      lines there for (21,21004) channel 3 or 4 (the client's send table has three tabs with u16 2, 3, 5, and 2 and 5
      are known) and logs other channels. In game: does joining a squad (/a N) open a tab, and what channel it sends Whispers from the battle box are not tried. Enter in battle needs DirectInput: tools/vinput.py enter:0.2 sends a line
- [ ] The client's own / commands, 2026-11-05 offline (ChatManager::SendMessage, 0x10386600). A chat line starting
      with / is a command. GM level 101..110 in CharacterOnline sets the GM byte (+0xb8); the emulator sends 101 for
      gm and 110 for admin (the gate gets it in the signed session key; a role change counts from the next login).
      GM words: kick (13,13041) and announce / say (21,21030 / 21031) are answered as !kick and !notice; tell is the
      normal whisper; banchat (21,21008) is !mute; moveto, hideme and damage go to the game server as (9,11000)
      u32 command | argument, and only moveto is done (the battle ticket carries the GM level); god and godspeed
      only change the GM's own client; bf does nothing. Real client 2026-11-05: / commands only work in the battle
      chat box (the hall's Lobby box sends a normal Broadcast line); battle base info (19,30040) must carry the GM
      byte too, or it is cleared on entering a battle; /announce 0 Battle hello showed "Battle" as a notice: the client
      reads the text with >>, so only its first word is sent. Since 2026-11-06 your own character gets no 30040, so
      the GM byte stays as CharacterOnline set it: try / commands in battle again. Not tried: /kick, /banchat, /moveto. Without the GM byte the letter after / picks a squad ("Detachment") action: /a N apply to join,
      /e N enter, /L leave, /l apply to be leader, /t N set the target zone (done 2026-11-19), /h hides the
      screen's windows and HUD (client only). Squads need teams first
- [x] goto <account> <x> <y> <z> (GM), 2026-11-05 offline: GS_GMSetLocation (19,33000) vec3 moves the player's own
      robot; the server moves it on the others too. Works across split servers (tools/test_split.py). Real client
      2026-11-12: goto test 38 86 -60 put the robot at 38, 81 (the ground), -60; the client drops it onto the ground
      at once. Also read, not used: GS_GMCommando (19,31000) u32 robot | u32 state | u32 on (1 = no physics body,
      2 = view mode)
- [x] notice <text>, real client 2026-11-02: "[Broadcast] Server: ..." in the hall chat; in battle the same line plus big
      red text in the middle for a few seconds. announcements.txt holds the hall scrolling bar
- [ ] (21,21048) task server notice list: u32 n | n x (str | u32), asked once at hall login. 2026-11-05, offline: dialog
      0x71 is the New Lobby; each line goes to its scrolling text (CNewHallUI::AddBroadcast), the u32 probably seconds.
      UpdateAllAnnouncement (21,21047) has a second observer that fills the same scrolling text and adds GM lines
      to chat. In game: does announcements.txt show twice in the New Lobby, and in what color (the row id is passed
      where a color may be)
- [x] Web admin page (tools/webadmin.py, 2026-10-30): one file, sends admin commands, local only; README explains
      the admin port so people can build their own. Login and an IP ban tried in a real browser
- [x] Checked in game 2026-10-30: kick drops the client to the login screen with no message; timed ban, permanent
      ban and IP ban each show their text at login; login works again after unban
- [x] Tell a kicked player why: kick, ban and IP ban send a Broadcast line (21,21514) from Server, then close after 1.5 s.
      A whisper showed in battle but not in the hall, which holds whispers back for a minute. Real client 2026-11-03:
      ban in the hall and IP ban in a battle both show "[Broadcast] Server: You were banned until ...: <reason>", then
      the login screen. GMKickRes (13,13041) is only the reply to a GM ("Kick %s Success!")
- [x] A kick now closes the socket as well: on Windows shutdown does not wake a blocked recv, so a client that ignored it
      stayed on the gate. A kicked player can still act for the 1.5 s of the notice, but can not chat
- [x] DisconnectByServer (19,30150, f32 seconds) ends the battle for that player: Record window with a countdown,
      then back to the lobby, no crash (in game 2026-10-30). No reason text. Used for round end, and since
      2026-11-18 by the GM command `unbattle <account> [reason]` (tools/test_chat.py, test_split.py; not tried in
      game): the robot leaves the match at once, the reason comes as a Server whisper, the player stays in the hall

## Disconnects (2026-10-29, in game 2026-10-30)
- [x] The client sends an FDP close packet (system, split id 4) when it leaves a battle: the player leaves at once
      (before: only after 15 s of silence)
- [x] Gate connection closed (client quit), logged in again, kicked, banned, new connection from the same client:
      the old game session closes
- [x] Others are told: robot shown destroyed, then GS_Object_Detach_Object (19,50002, u32 object id) and
      GS_Character_Delete_Character (19,30002, u32 char id). In game: 7 fake players left a real client's match, the
      client's robot list dropped them and it did not crash. If it ever does, set REMOVE_LEFT_PLAYERS = False
- [x] Watch a robot vanish on screen. Real client 2026-11-13: a scripted player (Bot0) stood in view; it left at
      22:11:12 and was gone from the screen 2 s later, and from the client's robot list. Real second client
      2026-12-17: the leader's client was closed in a match; the server logged it left at once, and on Bravo's
      screen "[IOWL]tester" was gone 2 s later and stayed gone; Bravo's client kept running
- [x] Time played is saved when a player leaves

## Split servers (2026-10-30, real client 2026-10-31)
- [x] MW_ROLE = login, gate or game; start_split.py runs them on one machine; tools/test_split.py checks them
- [x] Login signs the session key with Ed25519, a gate holds only the public key, each key works once. The battle
      ticket is a u32 and cannot be signed: the gate announces it to the game server, with the character
- [x] Private links (cluster.py): both ends prove they hold internal.key, every message is signed and numbered
- [x] Players go to the emptiest game server; stats and log lines go to the gate, and wait if it is away.
      2026-11-20: first to a game server with an open match on their battlefield (fullest first; game servers report
      the room in their load reports, every 2 s), so one battlefield's players are not spread over half-empty
      matches on several servers
- [x] who, matches, kick, ban and IP ban work across servers
- [x] Real client with 2 game servers (2026-10-31): the signed session key works, the character and stats load, a
      battle runs on the second game server
- [x] One gate per login server: each gate has its own characters.db, so a second would show different characters.
      Login refuses it. More gates need a shared character database (MariaDB) or one realm per gate
- [x] tools/test_failover.py kills and restarts login, gate and game servers: stats wait for the gate, logins and bans
      come back, a restarted server rejoins
- [x] A game server that dies: after 6 s the gate closes its players' sessions, which sends the client to the login
      screen. Real client, 2026-10-31: killed mid-battle, the client went to the login screen without a crash, logged
      back in and joined a battle on the other game server
- [x] tools/test_failover.py sometimes failed "game servers rejoin": two threads could print on one log line, and the
      test counted lines. log() now makes one write and the test counts messages
- [x] A hung server loses its link after 10 s; game servers send reports from their own thread, so the game loop never waits
- [x] A gate restart forgot used session keys: the gate now refuses keys issued before it started. A player logging
      in during the restart has to log in again
- [x] A gate crash lost up to 5 s of stats. Game servers now number their reports and keep them until the gate says
      they are on disk (every 5 s), and send them again on a new link. characters.db keeps the last number of each
      game server run, so the gate skips any it already has. Tested by killing the gate before its save
- [ ] Web site
- [x] MariaDB for a server too big for SQLite on one disk, 2026-11-19: MW_ACCOUNTS_DB / MW_CHARACTERS_DB =
      mariadb://user@host/db, password in MW_DB_PASSWORD (refused in the address), MW_DB_SSL_CA for TLS, PyMySQL.
      db.py keeps the SQLite queries and translates the few SQLite-only words; utf8mb4_bin so names compare as in
      SQLite; strict mode; a dropped connection is made again outside a transaction; rankings on a read-only
      connection. tools/to_mariadb.py moves an SQLite file into an empty MariaDB database. Tested on MariaDB 11.8:
      test_db.py (all of it, plus reconnect, rollback, read-only and moving), test_match and test_chat on MariaDB
      (only the file backup check differs: the backup command says to use mariadb-dump). Still one gate per login
      server: the gate caches characters and hands out ids itself.
      Security pass the same day (plus an independent review): every value bound, PyMySQL escaping follows
      NO_BACKSLASH_ESCAPES, TLS with MW_DB_SSL_CA is required and verified, local_infile off, password never in the
      address. Fixed: integer columns are BIGINT (the client's u32 model would have broken MariaDB saves), free text
      MEDIUMTEXT, utf8mb4_nopad_bin ('bob ' is not 'bob'), a transaction right after a dropped connection starts on a
      new one. Both databases: one character that cannot be saved (a NaN stat did it on SQLite too) no longer stops
      everyone's saves (each is then tried alone and the bad one waits, logged once), and the save thread never dies.
      Fixed later that day: the gate numbers event log lines itself, so when the link drops during a COMMIT that
      MariaDB applied anyway, writing the batch again adds nothing (it used to write those lines twice)
- [x] MariaDB again, 2026-12-24: the newer tables (questions, gift cards, exchange) on a real MariaDB 11.8: test_db,
      test_login (with its 1500 random orders), test_match and test_chat all pass there. Found while reading: when the
      link dropped during the COMMIT of an exchange order, a closed order or a gift card, the gate took it as not saved.
      If it was, the player kept the price and had the order too (Crystal or credits made from nothing), or lost what a
      closed order or a card gave. Now the gate asks the database how it ended (Store.settle / find_out), before
      every save and trade until it answers; meanwhile the player holds the lesser of the two. The link loss is
      simulated in tools/test_login.py, in all four ways for each of the three. Also fixed: a backup
      that failed answered with a Python error instead of the reason (always on MariaDB)
- [x] Every test_*.py runs on MariaDB, 2026-12-24 (MW_TEST_ACCOUNTS_DB / MW_TEST_CHARACTERS_DB, tools/tmpdir.py), and all
      pass on MariaDB 11.8, split servers and failover included. Fixed on the way: with MW_ACCOUNTS_DB,
      MW_CHARACTERS_DB or MW_STATE_DIR set for a live server, the tests, fuzzers and load test wrote their fake
      players into it. They now replace all three first (tools/test_db.py checks it)
- [x] The database away for a while (MariaDB restarts, a full disk), 2026-12-24: a request that needs it answers
      "Request Timeout" instead of dropping the player; buying, activating, friends, talents, fees and new characters
      stay in memory until the save thread gets them in; so do division changes (they were lost at the next restart);
      after a failed connect the server does not try again for a few seconds, as each try holds everyone up. An error
      while answering another server no longer ends the gate's link to it for good. Tested with every connection cut
      (tools/test_login.py: every request type) and by killing and restarting a real MariaDB. If the gate itself stops
      before the database is back, what waited is lost

## Storage (2026-10-30, tested offline)
- [x] db.py: SQLite. accounts.db (accounts, bans) only on login, characters.db only on the gate, none on game servers
- [x] Every query uses bound parameters; tools/test_db.py tries hostile names and checks no query is built from strings
- [x] Only what changed is written. 10000 characters saved, 800 of them playing: 49 ms per batch, a purchase 0.1 ms.
      The old JSON file took about 1 s per write at that size, before the disk
- [x] JSON files are imported once and renamed to *.imported; a broken one stops the server and is left alone
- [x] Characters load when their account is used, not all at start. The gate keeps every id, account and name, and
      the last 5000 accounts used (CACHE_ACCOUNTS; online ones and ones with unsaved changes always stay). Rankings
      are read from characters.db on a second, read-only connection. 50000 characters: start 0.2 s and 11 MB (was
      17 s and 240 MB), a login load 0.4 ms, a ranking 0.4 to 0.8 s once a minute without holding up the game
- [x] A save batch held the store lock about 0.3 ms per changed character (100 ms for 300): every item, talent
      and contact was written again even when only stats changed. Now a battle stats change writes only the stats
      it changed, unless something else of that character is waiting too. 300 characters with 12 items, 15 talents
      and 40 contacts each: 16 ms a batch (was 119 ms)
- [x] Admin command backup copies the databases into backups/ on each server while it runs. Copying the .db files by
      hand is only safe with the server stopped
- Load test, 2026-10-30, with SQLite: 800 of 800 fake players on 3 game servers, about 267 each: 14 ms tick (of 33), 45% of
  one core each, 6 MB/s out each (22 KB/s per player), no errors. Move delay median 32 ms, 99% 52 ms, max 87 ms. All
  800 characters reached characters.db. Bandwidth left as it is: far robots already get fewer moves
- Windows note: some antivirus programs delete server/tools/loadtest.py (and copies of it) shortly after it runs.
  `git restore server/tools/loadtest.py` brings it back. An exclusion for the repository folder should stop this

## Performance (2026-10-29)
- [x] One game loop thread for all matches at 30 ticks/s instead of a thread per match and a timer thread per shot
- [x] Events queued per player and sent once per tick, several to a packet (join: 43 messages in 16 packets)
- [x] Moves merged: each player gets only the newest position of each robot per tick
- [x] Robots more than 250 units away get position updates every 5th tick (since 2026-11-03: see Bandwidth below)
- [x] Lost reliable packets are resent (the client repeats its ack 3 times, or 4 s pass; it acks slowly)
- [x] Full matches: a battlefield opens another match after MW_MATCH_PLAYERS (32) players
- [x] Packet hex dumps were built for every packet even with MW_DEBUG off: now skipped (about a third of tick time)
- [x] tools/loadtest.py: fake players over the real protocol. Results on the dev PC (16 threads), 30 s in battle,
      players walking, firing and pinging:

      | players | matches | tick (of 33 ms) | server CPU | out | move delay median / 99% |
      |---------|---------|-----------------|------------|-----|-------------------------|
      | 64      | 2       | 5 ms            | 18%        | 1.4 MB/s | 36 / 42 ms |
      | 256     | 8       | 11 ms           | 37%        | 5.8 MB/s | -- |
      | 400     | 13      | 17 ms           | 60%        | 8.8 MB/s | 39 / 56 ms |

      2026-11-20: the shot sight checks (hills and walls, since 2026-11-05) had made 128 players cost 16-24 ms a tick,
      under 30 ticks/s, moves 99% within 236 ms. Terrain.clear now skips each 80-unit stretch of a shot that stays
      above the highest ground of its 8 x 8 cells (same answers, checked on every map): 128 players 8-11 ms, 30/s,
      move delay median 40, 99% 66 ms.
      Then at 256 players (was 23-33 ms, 23-28 ticks/s, moves 99% within 716 ms): Walls.near walks only the grid
      cells a shot crosses (was a lookup every 16 units; same answers on every map), and the per-tick move loop
      queues moves directly (no second lock per move). 256 players: 14 ms a tick, 30/s, CPU about 60%, move delay
      median 39, 99% 64 ms. 400 players: 27-32 ms a tick, 25-28/s, one core full, move delay median 320 ms: the
      limit of one game server process. What is left on top is sending (a system call per packet, the flush, the
      move loop); past about 300 players a gate should spread matches over more game servers (Split servers)
      One Python process should hold about 600 players before ticks run late. Past that: run matches in more
      processes (the split-server plan), or move the game server to a faster language.
- [x] Real client on the batched server (2026-10-30): login, join, walk, fire, die, respawn all fine, one resend seen
- [x] Bandwidth (2026-11-03, tested offline only): a viewer gets every move of a robot within 100 units or within
      its own or the robot's weapon range (fire_range, so 1250 for a ThunderStrike sniper); 5 a second for 150
      past that, 2 a second beyond. A robot that has not changed is sent once a second (moves are unreliable, so it
      is still sent now and then). Load test, 64 players, 32 per match, spread 300, Viper (range 250): 15.9 -> 14.1
      KB/s per player, same move delay. Packed together it stays about 22 KB/s: everyone is near and moving
- [x] Mid and far robots, real client 2026-11-03 (every move forced to 2 a second, a Frida probe reading where the
      client draws two target robots 30 times a second): between moves the client walks a robot on at its body
      speed (8). Dummies walked at 4 on a sine path, so they jumped back about 2 units at every move (0.8 at 5 a
      second). They now patrol at 8, at a steady speed: no jumps but at the turns (up to 4 units at 2 a second,
      under a degree on screen at that range). Players move with their own client's speed, so they should match too
- [x] Dummies kept walking after a turn or stop, real client 2026-11-04 (Frida reads of where the client draws them,
      against the server's moves): Robot::MoveTo never applies corrections under 15 units to our remote robots (see
      GS_Robot_Action in PROTOCOL.md), the client slides a robot on about a second after a stop, and speeds it up over
      about 4 s from a start. A stopped dummy stayed up to 9 units off for good. Now a robot standing for a second is
      sent 20 units up and then in place, in one packet: from then on it is exactly where the server has it
- [x] Walking robots drawn off the server's path, real client 2026-11-12 (Frida on Robot::doMove, see 50132 in
      PROTOCOL.md): another client's robot walks with a stored velocity and takes a new one only when it lands,
      every few seconds. After a turn it walked the old way for up to 3 s; from a stop it crept at 0.2 x speed.
      The server now sends the velocity (19,50132) on every start, stop and turn: dummies from their patrol,
      players from their steer flags, and from the way their reports go after a mouse turn (with the facing
      worked out from it, so a landing keeps it). Seen in game: dummies turn without the zig-zag, a scripted
      player's start, mouse turn and strafe stay on its path. Not tried: running (a body skill), two real clients
