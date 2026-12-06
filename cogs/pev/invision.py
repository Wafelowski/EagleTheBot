from datetime import date, datetime, timezone
import io
import json
import logging
import re

import aiomysql
import discord
import tomli
from discord.ext import commands
from cogs.pev.pev_db import get_connection, date_cnvrt

from cogs.pev.alt_account_analysis import assess_alt_account, format_assessment, interpolate

logger = logging.getLogger(__name__)

with open("configs/config.toml", "rb") as config:
    data = tomli.load(config)
    PREFIX = data["bot"]["prefix"]
    FOOTER = data["modules"]["embeds"]["footerCopyright"]
    FOOTER_IMG = data["modules"]["embeds"]["footerCopyrightImage"]
    ADMINISTRATORS = data["bot"]["roles"]["administrators"]
    MODERATORS = data["bot"]["roles"]["moderators"]


def format_timestamp(value):
    if not value:
        return "Brak"
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%d-%m-%Y %H:%M:%S")


def add_chunked_fields(embed, name, lines, max_fields=3, spoiler=False):
    """Add readable Discord fields without exceeding the 1024 character limit."""
    chunks = []
    chunk = ""
    if spoiler:
        spoiler = "||"
    else:
        spoiler = ""

    for line in lines:
        line = str(line)
        if len(line) > 1000:
            line = f"{line[:990]}..."

        if chunk and len(chunk) + len(line) + 1 > 1024:
            chunks.append(chunk)
            chunk = ""
        chunk = f"{chunk}\n{line}" if chunk else line

    if chunk:
        chunks.append(chunk)

    if not chunks:
        embed.add_field(name=name, value="Brak", inline=False)
        return

    if len(chunks) > max_fields:
        chunks = chunks[:max_fields]
        chunks[-1] = f"{chunks[-1][:990]}\n… Pełna lista w JSON."

    for index, value in enumerate(chunks):
        field_name = name if index == 0 else f"{name} (cd.)"
        embed.add_field(name=field_name, value=f"{spoiler}{value}{spoiler}", inline=False)


class Invision(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    STAFF = ADMINISTRATORS + MODERATORS

    @commands.command(aliases=["cu"])
    @commands.check_any(
        commands.has_any_role(*STAFF),
        # commands.has_guild_permissions(ban_members=True),
    )
    async def checkuser(self, ctx, profile):
        profile_match = re.fullmatch(
            r"(?:https?://(?:www\.)?polishemergencyv\.com/profile/)?"
            r"(?P<member_id>\d+)(?:-[^/?#]+)?/?(?:[?#].*)?",
            profile.strip(),
            flags=re.IGNORECASE,
        )
        if not profile_match:
            return await ctx.reply(
                f"Nie podano poprawnego profilu! \n```{PREFIX}checkuser <profil>\n"
                "<profil> - link do profilu lub ID użytkownika znajdujące się w linku\n```",
                mention_author=False,
            )

        member_id = profile_match.group("member_id")

        async with ctx.channel.typing():
            data = {}
            discord_id = None
            db = await get_connection()

            try:
                async with db.cursor(aiomysql.DictCursor) as cursor:
                    await cursor.execute(
                        """
                        SELECT member_id, name, member_group_id, email, joined, ip_address,
                            warn_level, warn_lastwarn, restrict_post, msg_count_total,
                            last_visit, last_activity, mod_posts, temp_ban,
                            members_seo_name, mgroup_others, pp_main_photo,
                            members_disable_pm
                        FROM polishxinvision.ipb_core_members
                        WHERE member_id = %s
                        """,
                        (member_id,),
                    )
                    member = await cursor.fetchone()
                    data["member"] = member

                    if not member:
                        await ctx.reply("Nie znaleziono użytkownika.", mention_author=True)
                        return

                    if member["pp_main_photo"]:
                        member["pp_main_photo"] = (
                            f"https://polishemergencyv.com/uploads/{member['pp_main_photo']}"
                        )

                    await cursor.execute(
                        """
                        SELECT device_key, ip_address
                        FROM polishxinvision.ipb_core_members_known_ip_addresses
                        WHERE member_id = %s
                        """,
                        (member_id,),
                    )
                    results = await cursor.fetchall()

                    data["devices"] = list(
                        dict.fromkeys(
                            row["device_key"] for row in results if row["device_key"]
                        )
                    )
                    data["ip_addresses"] = list(
                        dict.fromkeys(
                            row["ip_address"] for row in results if row["ip_address"]
                        )
                    )

                    data["other_users_same_ip"] = []
                    if data["ip_addresses"]:
                        placeholders = ", ".join(["%s"] * len(data["ip_addresses"]))
                        await cursor.execute(
                            f"""
                            SELECT m.member_id,
                                m.name,
                                COUNT(DISTINCT k.ip_address) AS ip_count,
                                GROUP_CONCAT(DISTINCT k.ip_address) AS ip_addresses
                            FROM polishxinvision.ipb_core_members_known_ip_addresses k
                            JOIN polishxinvision.ipb_core_members m
                                ON m.member_id = k.member_id
                            WHERE k.ip_address IN ({placeholders})
                                AND k.member_id != %s
                            GROUP BY m.member_id, m.name
                            """,
                            (*data["ip_addresses"], member_id),
                        )
                        results = await cursor.fetchall()
                        data["other_users_same_ip"] = [
                            {
                                "member_id": row["member_id"],
                                "name": row["name"],
                                "count": row["ip_count"],
                                "ip_addresses": (row["ip_addresses"] or "").split(","),
                            }
                            for row in results
                        ]

                    data["other_users_same_device"] = []
                    if data["devices"]:
                        placeholders = ", ".join(["%s"] * len(data["devices"]))
                        await cursor.execute(
                            f"""
                            SELECT m.member_id,
                                m.name,
                                COUNT(DISTINCT k.device_key) AS device_count,
                                GROUP_CONCAT(DISTINCT k.device_key) AS device_keys
                            FROM polishxinvision.ipb_core_members_known_devices k
                            JOIN polishxinvision.ipb_core_members m
                                ON m.member_id = k.member_id
                            WHERE k.device_key IN ({placeholders})
                                AND k.member_id != %s
                            GROUP BY m.member_id, m.name
                            """,
                            (*data["devices"], member_id),
                        )
                        results = await cursor.fetchall()
                        data["other_users_same_device"] = [
                            {
                                "member_id": row["member_id"],
                                "name": row["name"],
                                "count": row["device_count"],
                                "device_keys": (row["device_keys"] or "").split(","),
                            }
                            for row in results
                        ]

                    await cursor.execute(
                        """
                        SELECT token_identifier
                        FROM polishxinvision.ipb_core_login_links
                        WHERE token_member = %s
                        """,
                        (member_id,),
                    )
                    login_links = await cursor.fetchall()
                    data["discord_ids"] = list(
                        dict.fromkeys(
                            str(row["token_identifier"])
                            for row in login_links
                            if row["token_identifier"]
                        )
                    )
                    if data["discord_ids"]:
                        discord_id = data["discord_ids"][-1]

                data["pevmp_website"] = {}
                if discord_id:
                    async with db.cursor(aiomysql.DictCursor) as cursor:
                        await cursor.execute(
                            "SELECT * FROM pevmp_website.users WHERE discord = %s",
                            (discord_id,),
                        )
                        result = await cursor.fetchone()
                        if result:
                            for key, value in result.items():
                                if isinstance(value, (datetime, date)):
                                    result[key] = date_cnvrt(value)
                            data["pevmp_website"]["users"] = result

                        for table, key in (
                            ("users_patreon", "patreon"),
                            ("users_patreon_archive", "patreon_archive"),
                        ):
                            await cursor.execute(
                                f"""
                                SELECT discord, url, email, patreon_id, status,
                                    tier, last_charge, next_charge
                                FROM pevmp_website.{table}
                                WHERE discord = %s
                                """,
                                (discord_id,),
                            )
                            result = await cursor.fetchone()
                            if result:
                                for column, value in result.items():
                                    if isinstance(value, (datetime, date)):
                                        result[column] = date_cnvrt(value)
                            data["pevmp_website"][key] = result or False

                        await cursor.execute(
                            "SELECT * FROM pevmp_website.users_flags WHERE discord = %s",
                            (discord_id,),
                        )
                        flags = await cursor.fetchall()
                        for row in flags:
                            for key, value in row.items():
                                if isinstance(value, (datetime, date)):
                                    row[key] = date_cnvrt(value)
                        data["pevmp_website"]["users_flags"] = flags or False
            finally:
                db.close()

            member = data["member"]
            profile_url = (
                f"https://polishemergencyv.com/profile/"
                f"{member['member_id']}-{member['members_seo_name']}"
            )

            assessment = assess_alt_account(data)
            data["alt_account_assessment"] = assessment
            assessment_view = format_assessment(assessment)

            score = max(0, min(assessment.get("score", 0), 100))
            if score <= 30:
                color = interpolate((57, 255, 20), (0, 100, 0), score / 30)
            elif score <= 60:
                color = interpolate((139, 129, 0), (255, 255, 0), (score - 30) / 30)
            else:
                color = interpolate((139, 0, 0), (255, 49, 49), (score - 60) / 40)
            embedColor = discord.Color.from_rgb(*color)

            embed = discord.Embed(
                title="User Check",
                color=embedColor,
                timestamp=ctx.message.created_at,
                url=profile_url,
            )
            embed.add_field(name="--- ***Invision*** ---", value="\u200b", inline=False)
            embed.add_field(name="ID", value=f"`{data['member']['member_id']}`", inline=True)
            embed.add_field(name="Nick", value=f"||`{data['member']['name']}`||", inline=True)
            embed.add_field(name="Email", value=f"||`{data['member']['email']}`||", inline=True)

            embed.add_field(
                name="Dołączył",
                value=f"`{format_timestamp(member['joined'])}`",
                inline=True,
            )
            embed.add_field(
                name="Ostatnia wizyta",
                value=f"`{format_timestamp(member['last_visit'])}`",
                inline=True,
            )
            embed.add_field(
                name="Ostatnia aktywność",
                value=f"`{format_timestamp(member['last_activity'])}`",
                inline=True,
            )

            embed.add_field(
                name="Grupa (WIP)",
                value=f"`{member['member_group_id']}`",
                inline=True,
            )
            embed.add_field(
                name="Inne grupy (WIP)",
                value=f"`{member['mgroup_others']}`",
                inline=True,
            )
            embed.add_field(
                name="Liczba pryw. wiadomości",
                value=f"`{member['msg_count_total']}`",
                inline=True,
            )

            embed.add_field(
                name="Ostrzeżenia",
                value=f"`{member['warn_level'] or 0}`",
                inline=True,
            )
            embed.add_field(
                name="Ostatnie ostrzeżenie",
                value=f"`{format_timestamp(member['warn_lastwarn'])}`",
                inline=True,
            )
            embed.add_field(
                name="Zbanowany tymczasowo",
                value="`Tak`" if member["temp_ban"] else "`Nie`",
                inline=True,
            )

            embed.add_field(
                name="Zablokowane PM",
                value="`Tak`" if member["members_disable_pm"] else "`Nie`",
                inline=True,
            )
            embed.add_field(
                name="Ograniczone posty",
                value="`Tak`" if member["restrict_post"] else "`Nie`",
                inline=True,
            )
            embed.add_field(
                name="Moderowane posty",
                value="`Tak`" if member["mod_posts"] else "`Nie`",
                inline=True,
            )

            website = data["pevmp_website"]
            if any(website.values()):
                description = ["--- ***PEVMP Website*** ---"]
                website_user = website.get("users")
                if website_user:
                    description.extend([
                        f"**ID:** `{website_user['id']}`",
                        f"**Nick:** ||`{website_user['nick']}`||",
                        f"**Displayname:** ||`{website_user['displayname']}`||",
                        f"**Utworzono:** `{website_user['created_date']}`",
                        f"**Ostatnie logowanie:** `{website_user['login_date']}`",
                        f"**Zbanowany:** `{'Tak' if website_user['banned'] else 'Nie'}`",
                        f"**SteamID:** ||`{website_user['steamid'] or 'Brak'}`||",
                    ])

                patreon = website.get("patreon")
                if patreon:
                    description.extend([
                        f"\n**Patreon:** [Profil]({patreon['url']}), ||`{patreon['email']}`||, "
                        f"ID: `{patreon['patreon_id']}`",
                        f"**Status:** `{patreon['status']}` - `{patreon['tier']}`",
                        f"**Ostatnia płatność:** `{patreon['last_charge']}` -> "
                        f"`{patreon['next_charge']}`",
                    ])

                patreon_archive = website.get("patreon_archive")
                if patreon_archive:
                    description.extend([
                        "\n** \- Poprzednie konto Patreon - **",
                        f"**Patreon:** [Profil]({patreon_archive['url']}), "
                        f"||`{patreon_archive['email']}`||, ID: ||`{patreon_archive['patreon_id']}`||",
                        f"**Status:** `{patreon_archive['status']}` - "
                        f"`{patreon_archive['tier']}`",
                        f"**Ostatnia płatność:** `{patreon_archive['last_charge']}` -> "
                        f"`{patreon_archive['next_charge']}`",
                    ])

                embed.description = "\n".join(description)
            else:
                embed.add_field(
                    name="--- ***PEVMP Website*** ---",
                    value="Brak powiązanego konta.",
                    inline=False,
                )

            embed.add_field(name="--- ***Discord*** ---", value="\u200b", inline=False)
            embed.add_field(
                name="Discord ID",
                value=f"||`{discord_id or 'Brak powiązanego Discorda'}`||",
                inline=True,
            )
            if len(data["discord_ids"]) > 1:
                other_discord_ids = ", ".join(data["discord_ids"][:-1])
                embed.add_field(name="Inne Discord ID", value=f"||`{other_discord_ids}`||", inline=True)

            if member["pp_main_photo"]:
                embed.set_thumbnail(url=member["pp_main_photo"])
            embed.set_footer(text=f"UWAGA POUFNE!!!")

            # json_bytes = io.BytesIO(
            #     json.dumps(
            #         data,
            #         indent=2,
            #         ensure_ascii=False,
            #         default=str,
            #     ).encode("utf-8")
            # )

            related_embed = discord.Embed(
                title="Powiązani użytkownicy na stronie PEV",
                color=embedColor,
                timestamp=ctx.message.created_at,
                url=profile_url,
            )
            add_chunked_fields(
                related_embed,
                "Te same IP",
                [
                    f"`{user['name']}` (`{user['member_id']}`): "
                    f"{user['count']} wspólnych adresów"
                    for user in data["other_users_same_ip"]
                ],
                spoiler=True
            )
            add_chunked_fields(
                related_embed,
                "Inni użytkownicy z tego samego urządzenia",
                [
                    f"`{user['name']}` (`{user['member_id']}`): "
                    f"{user['count']} wspólnych urządzeń"
                    for user in data["other_users_same_device"]
                ],
                spoiler=True
            )
            related_embed.set_footer(text=f"UWAGA POUFNE!!!")

            assesment_embed = discord.Embed(
                title="User Check",
                color=embedColor,
                timestamp=ctx.message.created_at,
                url=profile_url,
            )
            assesment_embed.add_field(
                name="Ocena możliwego multikonta",
                value=assessment_view["summary"],
                inline=False,
            )
            add_chunked_fields(
                assesment_embed,
                "Uruchomione reguły",
                assessment_view["flag_lines"],
            )
            add_chunked_fields(
                assesment_embed,
                "Najbardziej powiązane konta",
                assessment_view["candidate_lines"],
                spoiler=True,
            )
            assesment_embed.set_footer(text=f"UWAGA POUFNE!!!")


            try:
                await ctx.author.send(
                    content="Znaleziono użytkownika.",
                    embed=embed,
                    # file=discord.File(json_bytes, filename=f"user_{member_id}.json", spoiler=True),
                )
                await ctx.author.send(embed=related_embed)
                await ctx.author.send(embed=assesment_embed)
            except discord.Forbidden:
                await ctx.reply(
                    "Nie mogę wysłać wiadomości prywatnej. Włącz DM-y i spróbuj ponownie.",
                    mention_author=True,
                )
                return

        await ctx.reply("Sprawdzono, wynik na DM.", mention_author=True)

    @checkuser.error
    async def checkuser_error(self, ctx, error):
        if isinstance(error, commands.errors.CommandInvokeError):
            error = error.original

        if isinstance(error, commands.errors.MissingRequiredArgument):
            await ctx.reply(
                f"Nie podano wszystkich argumentów! \n```{PREFIX}checkuser <profil>\n"
                "<profil> - link do profilu lub ID użytkownika znajdujące się w linku\n```",
                mention_author=False,
            )
        elif isinstance(error, commands.errors.CommandOnCooldown):
            await ctx.reply(
                f"Komenda jest na cooldownie! Spróbuj ponownie za "
                f"{round(error.retry_after, 2)} sekund(y).",
                mention_author=False,
            )
        elif isinstance(error, commands.errors.CheckFailure):
            await ctx.reply("Brak uprawnień!", mention_author=False)
        else:
            logger.error(
                "The checkuser command failed",
                exc_info=(type(error), error, error.__traceback__),
            )
            await ctx.reply(
                "Wystąpił błąd podczas sprawdzania użytkownika. "
                "Szczegóły zapisano w logach.",
                mention_author=False,
            )

    class RemoveEmbed_Button(discord.ui.View):
        def __init__(self, ctx):
            super().__init__()
            self.ctx = ctx

        @discord.ui.button(label="Usuń", style=discord.ButtonStyle.red)
        async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
            if self.ctx.author == interaction.user:
                await self.ctx.message.delete()
                await interaction.message.delete()
            else:
                await interaction.response.send_message("Brak uprawnień!", ephemeral=True)

    @commands.command()
    @commands.check_any(
        commands.has_any_role(*STAFF),
        commands.has_guild_permissions(ban_members=True),
    )
    async def giveverification(self, ctx, error):
        await ctx.reply("Nadano.", mention_author=True)

async def setup(bot):
    await bot.add_cog(Invision(bot))