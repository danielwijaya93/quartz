/**
 * Pure `@bot` mention filtering and ranking for the Quartz chat composer.
 */

export interface MentionableBot {
  id: string;
  name: string;
  enabled: boolean;
  wakeups?: {
    quartz?: {
      enabled?: boolean;
      allow_mentions?: boolean;
    };
  };
}

/** Return true if a bot is active and permits `@mention` wakeups in Quartz chat. */
export function isMentionableBot(bot: MentionableBot): boolean {
  if (!bot.enabled) return false;
  const quartz = bot.wakeups?.quartz;
  if (quartz) {
    if (quartz.enabled === false) return false;
    if (quartz.allow_mentions === false) return false;
  }
  return true;
}

function scoreBot(bot: MentionableBot, needle: string): number | null {
  if (needle === "") return 0;
  const id = bot.id.toLowerCase();
  const name = bot.name.toLowerCase();
  if (id.startsWith(needle)) return 0;
  if (name.startsWith(needle)) return 1;
  if (id.includes(needle)) return 2;
  if (name.includes(needle)) return 3;
  return null;
}

/** Filter and rank mentionable bots for an active `@query`. */
export function filterMentionBots<T extends MentionableBot>(
  bots: readonly T[],
  query: string,
  limit = 10,
): T[] {
  const needle = query.trim().toLowerCase();
  const scored: { bot: T; score: number }[] = [];
  for (const bot of bots) {
    if (!isMentionableBot(bot)) continue;
    const score = scoreBot(bot, needle);
    if (score !== null) scored.push({ bot, score });
  }
  scored.sort((a, b) => {
    if (a.score !== b.score) return a.score - b.score;
    return a.bot.id.localeCompare(b.bot.id);
  });
  return scored.slice(0, limit).map((item) => item.bot);
}
