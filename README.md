# R6 Korea Discord Bot

R6 Korea Discord Bot helps a Korean Rainbow Six Siege community organize custom matches. Members can host a match, sign up to play, or join the waiting list.

This public snapshot includes match hosting, moderation tools and Twitch Drops notifications. See the [setup guide](RUNNING.md) to run it with your own Discord bot and server IDs.

## Legend Division role

The stats.cc application is in the sandbox. We plan to use the API for an optional seasonal role. The verification feature is still in development.

1. A member will request the seasonal role by submitting their Ubisoft username in Discord.
2. The bot will immediately check the member's current rank and seasonal Legend Division record. A private Discord response will show the applicant their rank, region, rank points, regional leaderboard position and eligibility result.
3. Eligible members will receive a Discord role visible to other server members. The bot will recheck participating role holders once a day using batch profile requests.

Members will be able to withdraw and request removal of their stored verification data. The bot will respect profile privacy settings and credit stats.cc in its Discord profile and in the footer of each embed that displays API data.

Powered by [stats.cc](https://stats.cc).
