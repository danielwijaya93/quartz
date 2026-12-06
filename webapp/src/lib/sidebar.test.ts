import { describe, expect, it } from "vitest";
import {
  ARCHIVE_REASONS,
  archiveEntries,
  archiveReasonCounts,
  archiveReasonLabel,
  currentWorkspaceCwd,
  directoryLabel,
  displayTitle,
  EMPTY_SIDEBAR,
  filterArchiveEntries,
  filterWorkspaceGroups,
  folderBadge,
  formatAge,
  groupArchive,
  generalChats,
  groupSessions,
  isArchiveFilterActive,
  isVisible,
  NO_ARCHIVE_FILTER,
  parseSidebarPayload,
  pinnedSessions,
  readSidebarCollapseState,
  sameFolder,
  SIDEBAR_COLLAPSE_STORAGE_KEY,
  writeSidebarCollapseState,
  type ArchiveEntry,
  type ArchiveReason,
  type LiveSession,
  type SidebarPayload,
  type SidebarSession,
} from "./sidebar";

const NOW = Date.parse("2026-01-02T12:00:00Z");

function session(overrides: Partial<SidebarSession> = {}): SidebarSession {
  return {
    sessionId: "s1",
    cwd: "/home/x/project",
    title: "first prompt",
    updatedAt: "2026-01-02T06:00:00Z",
    origin: "web",
    cwdExists: true,
    ...overrides,
  };
}

function payload(overrides: Partial<SidebarPayload> = {}): SidebarPayload {
  return {
    sessions: [session()],
    sidebar: { ...EMPTY_SIDEBAR, workspaces: [] },
    ...overrides,
  };
}

describe("isVisible", () => {
  it("shows web sessions and hides untouched terminal sessions", () => {
    const state = { ...EMPTY_SIDEBAR };
    expect(isVisible(session(), state)).toBe(true);
    expect(isVisible(session({ origin: "cli" }), state)).toBe(false);
  });

  it("shows an imported terminal session", () => {
    const state = { ...EMPTY_SIDEBAR, importedSessions: ["s1"] };
    expect(isVisible(session({ origin: "cli" }), state)).toBe(true);
  });

  it("lets hidden win over everything, which is what Restore undoes", () => {
    const state = { ...EMPTY_SIDEBAR, importedSessions: ["s1"], hiddenSessions: ["s1"] };
    expect(isVisible(session(), state)).toBe(false);
  });
});

describe("displayTitle", () => {
  it("prefers a rename over the preview", () => {
    const state = { ...EMPTY_SIDEBAR, renames: { s1: "Sidebar work" } };
    expect(displayTitle(session(), state)).toBe("Sidebar work");
  });

  it("falls back to the preview, then to a name", () => {
    expect(displayTitle(session(), EMPTY_SIDEBAR)).toBe("first prompt");
    expect(displayTitle(session({ title: undefined }), EMPTY_SIDEBAR)).toBe("Untitled session");
    expect(displayTitle(session({ title: "   " }), EMPTY_SIDEBAR)).toBe("Untitled session");
  });
});

describe("groupSessions", () => {
  it("groups visible sessions under their folder, newest first", () => {
    const groups = groupSessions(
      payload({
        sessions: [
          session({ sessionId: "old", updatedAt: "2026-01-01T00:00:00Z" }),
          session({ sessionId: "new", updatedAt: "2026-01-02T00:00:00Z" }),
          session({ sessionId: "hidden-one", cwd: "/home/x/other", origin: "cli" }),
        ],
      }),
    );

    expect(groups).toHaveLength(1);
    expect(groups[0]?.label).toBe("project");
    expect(groups[0]?.sessions.map((row) => row.sessionId)).toEqual(["new", "old"]);
  });

  it("keeps a hand-added folder with no sessions, and puts it after used ones", () => {
    const groups = groupSessions(
      payload({
        sessions: [session()],
        sidebar: {
          ...EMPTY_SIDEBAR,
          workspaces: [
            { cwd: "/home/x/empty", label: "empty", cwdExists: true },
            { cwd: "/home/x/project", label: "project", cwdExists: true },
          ],
        },
      }),
    );

    expect(groups.map((group) => group.label)).toEqual(["project", "empty"]);
    expect(groups[1]?.sessions).toEqual([]);
  });

  it("drops a folder whose directory is gone, whether it arrived by hand or with a session", () => {
    const groups = groupSessions(
      payload({
        sessions: [session({ sessionId: "kept" }), session({ sessionId: "dead", cwd: "/home/x/gone", cwdExists: false })],
        sidebar: {
          ...EMPTY_SIDEBAR,
          workspaces: [
            { cwd: "/home/x/project", label: "project", cwdExists: true },
            { cwd: "/home/x/via-workspace", label: "via-workspace", cwdExists: false },
          ],
        },
      }),
    );

    expect(groups.map((group) => group.label)).toEqual(["project"]);
    expect(groups[0]?.sessions.map((row) => row.sessionId)).toEqual(["kept"]);
  });

  it("shows nothing at all on a first run full of dead folders", () => {
    // The state the product review started from: sixteen pytest temp folders, no
    // browser session yet. A folder nobody can start a session in is not a row.
    const groups = groupSessions(
      payload({
        sessions: [],
        sidebar: {
          ...EMPTY_SIDEBAR,
          workspaces: [
            { cwd: "/tmp/pytest-1", label: "pytest-1", cwdExists: false },
            { cwd: "/tmp/pytest-2", label: "pytest-2", cwdExists: false },
          ],
        },
      }),
    );
    expect(groups).toEqual([]);
  });

  it("does not duplicate a folder that is both hand-added and has sessions", () => {
    const groups = groupSessions(
      payload({
        sidebar: {
          ...EMPTY_SIDEBAR,
          workspaces: [{ cwd: "/home/x/project", label: "named by hand", cwdExists: true }],
        },
      }),
    );
    expect(groups).toHaveLength(1);
    expect(groups[0]?.label).toBe("named by hand");
    expect(groups[0]?.sessions).toHaveLength(1);
  });

  it("labels a folder that arrived with sessions", () => {
    expect(directoryLabel("/home/x/project")).toBe("project");
    expect(groupSessions(payload())[0]?.label).toBe("project");
  });
});

describe("sameFolder", () => {
  it("matches the live session to its folder, ignoring a trailing slash", () => {
    expect(sameFolder("/home/x/project", "/home/x/project")).toBe(true);
    expect(sameFolder("/home/x/project/", "/home/x/project")).toBe(true);
    expect(sameFolder("/home/x/project", "/home/x/project/")).toBe(true);
  });

  it("does not match a different folder, or one side that is empty", () => {
    expect(sameFolder("/home/x/project", "/home/x/projects")).toBe(false);
    expect(sameFolder("/home/x/project", "")).toBe(false);
    expect(sameFolder("", "")).toBe(false);
  });
});

describe("currentWorkspaceCwd", () => {
  function groupsFor(sessions: SidebarSession[], workspaces: SidebarPayload["sidebar"]["workspaces"] = []) {
    return groupSessions(payload({ sessions, sidebar: { ...EMPTY_SIDEBAR, workspaces } }));
  }

  it("names the live session's folder, even when the reported cwd disagrees", () => {
    // The reported bug: with a session in `alpha-research` selected, the server's
    // start folder and the session's own folder were both tinted. The session's row
    // is the stronger fact -- it arrived with the folder -- so it wins outright.
    const groups = groupsFor([
      session({ sessionId: "live", cwd: "/home/x/alpha-research" }),
      session({ sessionId: "other", cwd: "/home/x/start-folder" }),
    ]);
    const live: LiveSession = { sessionId: "live", cwd: "/home/x/start-folder" };

    expect(currentWorkspaceCwd(groups, live)).toBe("/home/x/alpha-research");
  });

  it("falls back to the reported folder only before the session has a row", () => {
    const groups = groupsFor([], [{ cwd: "/home/x/fresh", label: "fresh", cwdExists: true }]);

    expect(currentWorkspaceCwd(groups, { sessionId: "brand-new", cwd: "/home/x/fresh/" })).toBe(
      "/home/x/fresh",
    );
  });

  it("answers with a group's own cwd, so at most one group can match it", () => {
    // Two hand-added folders that differ only by a trailing slash must not both
    // compare equal to the answer: the return value is one of them, verbatim.
    const groups = [
      { cwd: "/home/x/project", label: "project", sessions: [] },
      { cwd: "/home/x/project/", label: "project", sessions: [] },
    ];
    const current = currentWorkspaceCwd(groups, { sessionId: "", cwd: "/home/x/project" });

    expect(groups.filter((group) => group.cwd === current)).toHaveLength(1);
  });

  it("says nothing when neither fact names a folder on screen", () => {
    const groups = groupsFor([session({ sessionId: "s1", cwd: "/home/x/project" })]);

    expect(currentWorkspaceCwd(groups, { sessionId: "", cwd: "" })).toBeNull();
    expect(currentWorkspaceCwd(groups, { sessionId: "", cwd: "/home/x/elsewhere" })).toBeNull();
    expect(currentWorkspaceCwd([], { sessionId: "s1", cwd: "/home/x/project" })).toBeNull();
  });
});

describe("folderBadge", () => {
  const fresh = { cwd: "/home/x/fresh", label: "fresh", sessions: [] };

  it("says new only for the live folder whose session has no row yet", () => {
    expect(folderBadge(fresh, { sessionId: "live", cwd: "/home/x/fresh" }, [])).toBe("new");
  });

  it("stops saying new once that session has a message", () => {
    // A log on disk is what "has a message" means here: it is the payload's own row.
    const sessions = [session({ sessionId: "live", cwd: "/home/x/elsewhere" })];
    expect(folderBadge(fresh, { sessionId: "live", cwd: "/home/x/fresh" }, sessions)).toBe("empty");
  });

  it("says empty for any other folder, so an unused one stops reading as onboarding", () => {
    const old = { cwd: "/home/x/old", label: "old", sessions: [] };
    expect(folderBadge(old, { sessionId: "live", cwd: "/home/x/fresh" }, [])).toBe("empty");
    expect(folderBadge(old, { sessionId: "", cwd: "" }, [])).toBe("empty");
  });

  it("says nothing at all for a folder that has sessions", () => {
    const used = { cwd: "/home/x/project", label: "project", sessions: [session()] };
    expect(folderBadge(used, { sessionId: "s1", cwd: "/home/x/project" }, [session()])).toBeNull();
  });
});

describe("archiveEntries", () => {
  it("lists what the sidebar is not showing, with what it would take", () => {
    const entries = archiveEntries(
      payload({
        sessions: [
          session({ sessionId: "web-hidden" }),
          session({ sessionId: "cli-new", origin: "cli", updatedAt: "2026-01-02T09:00:00Z" }),
          session({ sessionId: "web-visible", updatedAt: "2026-01-01T00:00:00Z" }),
        ],
        sidebar: { ...EMPTY_SIDEBAR, hiddenSessions: ["web-hidden"] },
      }),
    );

    expect(entries.map((entry) => entry.session.sessionId)).toEqual(["cli-new", "web-hidden"]);
    expect(entries[0]).toMatchObject({ hidden: false, needsImport: true });
    expect(entries[1]).toMatchObject({ hidden: true, needsImport: false });
  });

  it("keeps a session whose folder is gone reachable, and says why it is here", () => {
    const entries = archiveEntries(
      payload({
        sessions: [
          session({ sessionId: "dead-folder", cwdExists: false }),
          session({ sessionId: "listed" }),
        ],
      }),
    );

    expect(entries.map((entry) => entry.session.sessionId)).toEqual(["dead-folder"]);
    expect(entries[0]).toMatchObject({ missingFolder: true });
  });

  it("asks for both an import and a restore when a terminal session was archived", () => {
    const entries = archiveEntries(
      payload({
        sessions: [session({ origin: "cli" })],
        sidebar: { ...EMPTY_SIDEBAR, hiddenSessions: ["s1"] },
      }),
    );
    expect(entries[0]).toMatchObject({ hidden: true, needsImport: true });
  });
});

describe("archive reasoning, filtering and grouping", () => {
  /** The rows a dialog would draw, from the same payload the sidebar gets. */
  function entriesFrom(
    sessions: SidebarSession[],
    sidebar: Partial<SidebarPayload["sidebar"]> = {},
  ): ArchiveEntry[] {
    return archiveEntries(payload({ sessions, sidebar: { ...EMPTY_SIDEBAR, ...sidebar } }));
  }

  const HIDDEN = session({ sessionId: "hidden-one", cwd: "/home/x/alpha", title: "deploy notes" });
  const TERMINAL = session({
    sessionId: "terminal-one",
    cwd: "/home/x/beta",
    title: "script run",
    origin: "cli",
    updatedAt: "2026-01-02T05:00:00Z",
  });
  const ORPHAN = session({
    sessionId: "orphan",
    cwd: "/home/x/gone-worktree",
    title: "old branch work",
    cwdExists: false,
    updatedAt: "2026-01-02T04:00:00Z",
  });
  const ALL = entriesFrom([HIDDEN, TERMINAL, ORPHAN], {
    hiddenSessions: ["hidden-one"],
  });

  it("gives every row a reason, and the reason is what a filter chip asks about", () => {
    expect(ALL.map((entry) => entry.reasons)).toEqual([
      ["hidden"],
      ["terminal"],
      ["missing-folder"],
    ]);
  });

  it("collects several reasons on one row without inventing an order", () => {
    const [both] = entriesFrom(
      [session({ sessionId: "both", origin: "cli", cwdExists: false, title: "both" })],
      { hiddenSessions: ["both"] },
    );
    // The same order the chips are drawn in, so "why is this here" reads left to right.
    expect(both?.reasons).toEqual([...ARCHIVE_REASONS]);
  });

  it("counts each reason once per row, for the chip labels", () => {
    const counts = archiveReasonCounts(ALL);
    expect(counts).toEqual({ hidden: 1, terminal: 1, "missing-folder": 1 });
  });

  it("filters by title and by folder, case-insensitively", () => {
    const byTitle = filterArchiveEntries(ALL, { query: "DEPLOY", reasons: [] }, EMPTY_SIDEBAR);
    expect(byTitle.map((entry) => entry.session.sessionId)).toEqual(["hidden-one"]);

    // "where was that worktree thing" is a folder question, not a title one.
    const byFolder = filterArchiveEntries(ALL, { query: "gone-worktree", reasons: [] }, EMPTY_SIDEBAR);
    expect(byFolder.map((entry) => entry.session.sessionId)).toEqual(["orphan"]);
  });

  it("filters by a rename, because that is the name the person gave it", () => {
    const entries = entriesFrom([HIDDEN], {
      hiddenSessions: ["hidden-one"],
      renames: { "hidden-one": "Prod rollout" },
    });
    const found = filterArchiveEntries(
      entries,
      { query: "prod", reasons: [] },
      { ...EMPTY_SIDEBAR, renames: { "hidden-one": "Prod rollout" } },
    );
    expect(found).toHaveLength(1);
  });

  it("treats reasons as OR, so a row that is hidden and orphaned shows in both views", () => {
    const both = session({ sessionId: "both", cwd: "/home/x/gone", cwdExists: false });
    const entries = entriesFrom([both, TERMINAL], { hiddenSessions: ["both"] });

    const hidden = filterArchiveEntries(entries, { query: "", reasons: ["hidden"] }, EMPTY_SIDEBAR);
    const missing = filterArchiveEntries(
      entries,
      { query: "", reasons: ["missing-folder"] },
      EMPTY_SIDEBAR,
    );
    expect(hidden.map((entry) => entry.session.sessionId)).toEqual(["both"]);
    expect(missing.map((entry) => entry.session.sessionId)).toEqual(["both"]);
  });

  it("keeps everything when nothing is filtered, and nothing when both filters miss", () => {
    expect(filterArchiveEntries(ALL, NO_ARCHIVE_FILTER, EMPTY_SIDEBAR)).toHaveLength(3);
    expect(isArchiveFilterActive(NO_ARCHIVE_FILTER)).toBe(false);

    const nothing = filterArchiveEntries(
      ALL,
      { query: "no such session", reasons: ["missing-folder"] },
      EMPTY_SIDEBAR,
    );
    expect(nothing).toEqual([]);
  });

  it("treats a whitespace-only query as no query rather than as a filter that hides all", () => {
    expect(isArchiveFilterActive({ query: "   ", reasons: [] })).toBe(false);
    expect(filterArchiveEntries(ALL, { query: "   ", reasons: [] }, EMPTY_SIDEBAR)).toHaveLength(3);
  });

  it("groups rows by folder, newest folder first and rows already newest first", () => {
    const older = session({
      sessionId: "older-in-alpha",
      cwd: "/home/x/alpha",
      title: "older",
      updatedAt: "2026-01-01T00:00:00Z",
      origin: "cli",
    });
    const entries = entriesFrom([older, HIDDEN, TERMINAL], { hiddenSessions: ["hidden-one"] });
    const groups = groupArchive(entries);

    expect(groups.map((group) => group.label)).toEqual(["alpha", "beta"]);
    expect(groups[0]?.entries.map((entry) => entry.session.sessionId)).toEqual([
      "hidden-one",
      "older-in-alpha",
    ]);
  });

  it("marks a group whose folder is gone, so the section explains itself once", () => {
    const groups = groupArchive(ALL);
    const orphan = groups.find((group) => group.label === "gone-worktree");
    expect(orphan?.folderMissing).toBe(true);
    expect(groups.find((group) => group.label === "alpha")?.folderMissing).toBe(false);
  });

  it("names a reason for the chip in words a person reads", () => {
    const labels: Record<ArchiveReason, string> = {
      hidden: archiveReasonLabel("hidden"),
      terminal: archiveReasonLabel("terminal"),
      "missing-folder": archiveReasonLabel("missing-folder"),
    };
    expect(labels).toEqual({
      hidden: "Hidden",
      terminal: "Terminal",
      "missing-folder": "Folder removed",
    });
  });
});

describe("formatAge", () => {
  it("uses the compact shapes a sidebar row can carry", () => {
    expect(formatAge("2026-01-02T11:59:30Z", NOW)).toBe("now");
    expect(formatAge("2026-01-02T06:00:00Z", NOW)).toBe("6h");
    expect(formatAge("2025-12-31T12:00:00Z", NOW)).toBe("2d");
    expect(formatAge("2025-11-02T12:00:00Z", NOW)).toBe("2mo");
  });

  it("says nothing for a timestamp it cannot read", () => {
    expect(formatAge("", NOW)).toBe("");
    expect(formatAge("not a date", NOW)).toBe("");
  });
});

describe("parseSidebarPayload", () => {
  it("reads the documented shape", () => {
    const parsed = parseSidebarPayload({
      sessions: [
        {
          sessionId: "s1",
          cwd: "/w",
          title: "hi",
          updatedAt: "2026-01-01T00:00:00Z",
          origin: "web",
          cwdExists: false,
        },
      ],
      sidebar: {
        version: 1,
        hiddenSessions: ["s2"],
        importedSessions: ["s3"],
        renames: { s2: "kept", s4: "  " },
        workspaces: [{ cwd: "/w", label: "w", cwdExists: true }],
      },
    });

    expect(parsed.sessions[0]).toEqual({
      sessionId: "s1",
      cwd: "/w",
      title: "hi",
      updatedAt: "2026-01-01T00:00:00Z",
      origin: "web",
      cwdExists: false,
    });
    expect(parsed.sidebar.hiddenSessions).toEqual(["s2"]);
    expect(parsed.sidebar.renames).toEqual({ s2: "kept" });
  });

  it("treats a missing origin as a terminal session", () => {
    const parsed = parseSidebarPayload({ sessions: [{ sessionId: "s1", cwd: "/w" }], sidebar: {} });
    expect(parsed.sessions[0]?.origin).toBe("cli");
    expect(parsed.sessions[0]?.cwdExists).toBe(true);
  });

  it("throws rather than rendering an empty sidebar for a malformed body", () => {
    expect(() => parseSidebarPayload({ sidebar: {} })).toThrow(/no sessions array/);
    expect(() => parseSidebarPayload(null)).toThrow(/Malformed/);
    expect(() => parseSidebarPayload({ sessions: ["nope"], sidebar: {} })).toThrow(/Malformed/);
  });
});

describe("filterWorkspaceGroups", () => {
  const s1 = session({
    sessionId: "s1",
    cwd: "/work/alpha",
    title: "Fix login race",
    updatedAt: "2026-01-02T10:00:00Z",
  });
  const s2 = session({
    sessionId: "s2",
    cwd: "/work/alpha",
    title: "Add dark mode",
    updatedAt: "2026-01-02T09:00:00Z",
  });
  const s3 = session({
    sessionId: "s3",
    cwd: "/work/beta",
    title: "Deploy script",
    updatedAt: "2026-01-02T08:00:00Z",
  });
  const groups = groupSessions({
    sessions: [s1, s2, s3],
    sidebar: EMPTY_SIDEBAR,
  });

  it("returns all groups for an empty or whitespace query", () => {
    expect(filterWorkspaceGroups(groups, "", EMPTY_SIDEBAR)).toHaveLength(2);
    expect(filterWorkspaceGroups(groups, "   ", EMPTY_SIDEBAR)).toHaveLength(2);
  });

  it("keeps all sessions in a folder when the folder name matches", () => {
    const result = filterWorkspaceGroups(groups, "alpha", EMPTY_SIDEBAR);
    expect(result).toHaveLength(1);
    expect(result[0]?.sessions.map((s) => s.sessionId)).toEqual(["s1", "s2"]);
  });

  it("filters sessions by title and omits groups with no matches", () => {
    const result = filterWorkspaceGroups(groups, "login", EMPTY_SIDEBAR);
    expect(result).toHaveLength(1);
    expect(result[0]?.sessions.map((s) => s.sessionId)).toEqual(["s1"]);
  });

  it("returns an empty array when nothing matches", () => {
    expect(filterWorkspaceGroups(groups, "nonexistent", EMPTY_SIDEBAR)).toEqual([]);
  });
});

describe("pinnedSessions", () => {
  const s1 = session({
    sessionId: "s1",
    cwd: "/work/alpha",
    title: "Pinned first",
    updatedAt: "2026-01-02T08:00:00Z",
  });
  const s2 = session({
    sessionId: "s2",
    cwd: "/work/beta",
    title: "Pinned newer",
    updatedAt: "2026-01-02T10:00:00Z",
  });
  const s3 = session({
    sessionId: "s3",
    cwd: "/work/beta",
    title: "Hidden pinned",
    updatedAt: "2026-01-02T11:00:00Z",
  });
  const s4 = session({
    sessionId: "s4",
    cwd: "/work/gone",
    title: "Missing folder pinned",
    cwdExists: false,
    updatedAt: "2026-01-02T12:00:00Z",
  });

  it("returns visible pinned sessions in pin order, excluding hidden and missing-folder ones", () => {
    const result = pinnedSessions({
      sessions: [s1, s2, s3, s4],
      sidebar: {
        ...EMPTY_SIDEBAR,
        pinnedSessions: ["s1", "s2", "s3", "s4"],
        hiddenSessions: ["s3"],
      },
    });
    expect(result.map((s) => s.sessionId)).toEqual(["s1", "s2"]);
  });

  it("filters pinned sessions by title or folder name", () => {
    const data: SidebarPayload = {
      sessions: [s1, s2],
      sidebar: { ...EMPTY_SIDEBAR, pinnedSessions: ["s1", "s2"] },
    };
    expect(pinnedSessions(data, "alpha").map((s) => s.sessionId)).toEqual(["s1"]);
    expect(pinnedSessions(data, "newer").map((s) => s.sessionId)).toEqual(["s2"]);
  });
});

describe("sidebar collapse persistence", () => {
  it("returns defaults when storage is absent or malformed", () => {
    expect(readSidebarCollapseState(undefined)).toEqual({
      folders: {},
      pinned: true,
    });
    expect(
      readSidebarCollapseState({
        getItem: () => "not-json{",
      }),
    ).toEqual({
      folders: {},
      pinned: true,
    });
    expect(
      readSidebarCollapseState({
        getItem: () => JSON.stringify({ folders: { "/a": "yes", "/b": false }, pinned: "no" }),
      }),
    ).toEqual({
      folders: { "/b": false },
      pinned: true,
    });
  });

  it("round-trips valid collapse state through storage", () => {
    const store = new Map<string, string>();
    const storage = {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => {
        store.set(key, value);
      },
    };
    const state = {
      folders: { "/work/api": false, "/work/web": true },
      pinned: true,
    };
    writeSidebarCollapseState(state, storage);
    expect(store.has(SIDEBAR_COLLAPSE_STORAGE_KEY)).toBe(true);
    expect(readSidebarCollapseState(storage)).toEqual(state);
  });
});

describe("generalChats", () => {
  const chatsDir = "/home/u/.quartz/chats";
  const chat1 = session({
    sessionId: "c1",
    cwd: chatsDir,
    title: "Quick question",
    updatedAt: "2026-01-02T10:00:00Z",
  });
  const chat2 = session({
    sessionId: "c2",
    cwd: chatsDir,
    title: "Another chat",
    updatedAt: "2026-01-02T12:00:00Z",
  });
  const ws = session({
    sessionId: "w1",
    cwd: "/work/alpha",
    title: "Repo work",
    updatedAt: "2026-01-02T11:00:00Z",
  });

  it("returns general chats newest-first and excludes them from workspace groups", () => {
    const data: SidebarPayload = {
      sessions: [chat1, chat2, ws],
      sidebar: EMPTY_SIDEBAR,
      generalChatsDir: chatsDir,
    };
    expect(generalChats(data).map((s) => s.sessionId)).toEqual(["c2", "c1"]);
    const groups = groupSessions(data);
    expect(groups.map((g) => g.cwd)).toEqual(["/work/alpha"]);
  });

  it("excludes multi-bot and legacy bot folders from workspace groups without matching sibling paths", () => {
    const botsDir = "/home/u/.quartz/bots";
    const legacyBotDir = "/home/u/.quartz/bot";
    const parsed = parseSidebarPayload({
      sessions: [
        session({ sessionId: "b1", cwd: `${botsDir}/default`, title: "Imu" }),
        session({ sessionId: "b2", cwd: `${botsDir}/research`, title: "Research" }),
        session({ sessionId: "b3", cwd: legacyBotDir, title: "Imu" }),
        session({ sessionId: "s1", cwd: `${botsDir}-other`, title: "Sibling 1" }),
        session({ sessionId: "s2", cwd: `${legacyBotDir}-notes`, title: "Sibling 2" }),
        ws,
      ],
      sidebar: {
        ...EMPTY_SIDEBAR,
        workspaces: [
          { cwd: `${botsDir}/default`, label: "default", cwdExists: true },
          { cwd: legacyBotDir, label: "bot", cwdExists: true },
        ],
      },
      generalChatsDir: chatsDir,
      botsDir,
      legacyBotDir,
    });
    expect(parsed.botsDir).toBe(botsDir);
    expect(parsed.legacyBotDir).toBe(legacyBotDir);
    const groups = groupSessions(parsed);
    expect(groups.map((g) => g.cwd).sort()).toEqual([
      `${legacyBotDir}-notes`,
      `${botsDir}-other`,
      "/work/alpha",
    ]);
  });
});
