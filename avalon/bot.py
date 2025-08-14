"""Main Discord bot for The Resistance: Avalon."""

import os
import logging
import asyncio
import random
from typing import Dict
import discord
from discord.ext import commands
from discord import app_commands
from dotenv import load_dotenv

from .ai_player import AIPlayer
from .game import AvalonGame, GameState
from .config import TWO_FAIL_MISSIONS
from .views import (
    JoinGameView, TeamVoteView, GameView, MissionVoteView,
    create_lobby_embed, create_game_embed, create_role_embed,
    send_role_dms, send_game_over_message, send_roles_banner,
    ProposeTeamView, AssassinateView
)

# Load environment variables
load_dotenv()

# Setup logging
DEBUG_MODE = os.getenv('DEBUG_MODE', 'false').lower() == 'true'
logging.basicConfig(
    level=logging.DEBUG if DEBUG_MODE else logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('avalon_bot.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Bot setup
intents = discord.Intents.default()
intents.members = True
intents.message_content = True  # Required for proper interaction handling
bot = commands.Bot(command_prefix='!', intents=intents)

# Store active games by channel ID
active_games: Dict[int, AvalonGame] = {}
active_games_lock = asyncio.Lock()

# Per-channel locks to avoid race conditions during game creation and critical flows
active_channel_locks: Dict[int, asyncio.Lock] = {}
_locks_guard = asyncio.Lock()

async def get_channel_lock(channel_id: int) -> asyncio.Lock:
    """Get or create a per-channel asyncio.Lock in a race-free manner."""
    lock = active_channel_locks.get(channel_id)
    if lock is None:
        async with _locks_guard:
            lock = active_channel_locks.get(channel_id)
            if lock is None:
                lock = asyncio.Lock()
                active_channel_locks[channel_id] = lock
    return lock


@bot.event
async def on_ready():
    """Bot startup event."""
    logger.info(f'{bot.user} has connected to Discord!')
    try:
        # Log invite URL to ensure the bot is invited with the correct scopes
        invite_url = (
            f"https://discord.com/api/oauth2/authorize?client_id={bot.user.id}"
            f"&scope=bot%20applications.commands&permissions=0"
        )
        logger.info(f"Invite URL (includes applications.commands): {invite_url}")

        # Sync global commands (may take time to propagate to clients)
        synced = await bot.tree.sync()
        logger.info(f'Synced {len(synced)} command(s)')
        if DEBUG_MODE:
            logger.debug(f'Available commands: {[cmd.name for cmd in synced]}')

        # Also sync commands per guild for immediate availability in servers
        for guild in bot.guilds:
            try:
                await bot.tree.sync(guild=guild)
                logger.info(f'Synced commands to guild {guild.name} ({guild.id})')
            except Exception as ge:
                logger.error(f'Failed to sync commands to guild {guild.id}: {ge}')
    except Exception as e:
        logger.error(f'Failed to sync commands: {e}')


@bot.event
async def on_command_error(ctx, error):
    """Handle command errors."""
    logger.error(f'Command error in {ctx.command}: {error}')


@bot.event  
async def on_application_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    """Handle slash command errors."""
    logger.error(f'Slash command error: {error}')
    if not interaction.response.is_done():
        await interaction.response.send_message(f"An error occurred: {str(error)}", ephemeral=True)


@bot.tree.command(name="avalon_start", description="Start a new game of The Resistance: Avalon")
async def avalon_start(interaction: discord.Interaction):
    """Start a new Avalon game."""
    await interaction.response.defer()  # Acknowledge the interaction immediately
    
    channel_id = interaction.channel_id
    logger.info(f"Game start requested by {interaction.user.display_name} in channel {channel_id}")
    # Guard against concurrent game creation in this channel
    channel_lock = await get_channel_lock(channel_id)
    async with channel_lock:
        if channel_id in active_games:
            logger.warning(f"Game start failed - already active game in channel {channel_id}")
            await interaction.followup.send("There's already an active game in this channel!", ephemeral=True)
            return
        
        # Create new game
        game = AvalonGame(channel_id, interaction.user.id)
        async with active_games_lock:
            active_games[channel_id] = game
        
        # Add the host as the first player
        await game.add_player(interaction.user.id, interaction.user.display_name)
        logger.info(f"New game created in channel {channel_id}, host: {interaction.user.display_name}")
        
        # Create and send lobby embed
        embed = create_lobby_embed(game)
        view = JoinGameView(game, active_games)
        
        await interaction.followup.send(embed=embed, view=view)


@bot.tree.command(name="avalon_abort", description="Abort the current Avalon game (host only)")
async def avalon_abort(interaction: discord.Interaction):
    """Abort the current game if requested by the host."""
    await interaction.response.defer(ephemeral=True)

    channel_id = interaction.channel_id
    channel_lock = await get_channel_lock(channel_id)
    async with channel_lock:
        async with active_games_lock:
            game = active_games.get(channel_id)

        if not game:
            await interaction.followup.send("No active game in this channel.", ephemeral=True)
            return

        if interaction.user.id != game.host_id:
            await interaction.followup.send("Only the game creator can abort the game.", ephemeral=True)
            return

        # Announce and cleanup
        channel = bot.get_channel(channel_id)
        if channel:
            await channel.send(f"⛔ Game aborted by <@{interaction.user.id}>.")
        await cleanup_game(game)

    await interaction.followup.send("Game aborted.", ephemeral=True)

async def cleanup_game(game: AvalonGame):
    """Clean up a game from the active lists."""
    async with active_games_lock:
        if game.channel_id in active_games:
            del active_games[game.channel_id]
    async with active_ai_players_lock:
        if game.channel_id in active_ai_players:
            del active_ai_players[game.channel_id]
    logger.info(f"Game in channel {game.channel_id} has ended and been cleaned up.")


# Debug commands (only available in debug mode)
if DEBUG_MODE:
    @bot.tree.command(name="debug_game_state", description="[DEBUG] Show current game state")
    async def debug_game_state(interaction: discord.Interaction):
        """Debug command to show game state."""
        await interaction.response.defer(ephemeral=True)
        channel_id = interaction.channel_id
        if channel_id not in active_games:
            await interaction.followup.send("No active game in this channel.", ephemeral=True)
            return
        
        game = active_games[channel_id]
        debug_info = f"""
**Game State**: {game.state.value}
**Players**: {len(game.players)}
**Current Round**: {game.current_round}
**Leader Index**: {game.current_leader_index}
**Vote Track**: {game.vote_track}
**Proposed Team**: {game.proposed_team}
**Team Votes**: {len(game.team_votes)}/{len(game.players)}
**Mission Votes**: {len(game.mission_votes)}/{len(game.proposed_team)}
        """
        
        await interaction.followup.send(f"```{debug_info}```", ephemeral=True)
    
    @bot.tree.command(name="debug_add_bots", description="[DEBUG] Add AI players to test game")
    async def debug_add_bots(interaction: discord.Interaction, count: int = 4):
        """Debug command to add bot players for testing."""
        await interaction.response.defer(ephemeral=True)
        channel_id = interaction.channel_id
        async with active_games_lock:
            if channel_id not in active_games:
                await interaction.followup.send("No active game in this channel.")
                return
            game = active_games[channel_id]

        if game.state != GameState.LOBBY:
            await interaction.followup.send("Can only add bots during lobby phase.")
            return
        
        async with active_ai_players_lock:
            if channel_id not in active_ai_players:
                active_ai_players[channel_id] = {}
        
        added = 0
        for i in range(count):
            fake_id = 999900 + i  # Use fake IDs for test players
            if await game.add_player(fake_id, f"TestBot{i+1}", is_ai=True):
                player = next(p for p in game.players if p.user_id == fake_id)
                async with active_ai_players_lock:
                    active_ai_players[channel_id][fake_id] = AIPlayer(game, player)
                added += 1
        
        logger.debug(f"Added {added} test bots to game in channel {channel_id}")
        await interaction.followup.send(f"Added {added} test players!")
    
    @bot.tree.command(name="debug_force_start", description="[DEBUG] Force start game with current players")
    async def debug_force_start(interaction: discord.Interaction):
        """Debug command to force start a game."""
        await interaction.response.defer(ephemeral=True)
        channel_id = interaction.channel_id
        if channel_id not in active_games:
            await interaction.followup.send("No active game in this channel.", ephemeral=True)
            return
        
        game = active_games[channel_id]
        if len(game.players) < 5:
            await interaction.followup.send("Need at least 5 players to start.", ephemeral=True)
            return
        
        async with game.lock:
            game.assign_roles()
        logger.debug(f"Force started game in channel {channel_id}")
        
        # Send role information via DMs (skip for test bots)
        await send_role_dms(game, bot)
        # Post roles banner once
        await send_roles_banner(game, bot)
        
        await interaction.followup.send("Game force started!", ephemeral=True)
        
        await run_ai_players(game)

    @bot.tree.command(name="debug_force_good_win", description="[DEBUG] Force good to 3 mission successes and enter assassination phase")
    async def debug_force_good_win(interaction: discord.Interaction):
        """Force the game into the assassination phase as if good completed 3 missions."""
        await interaction.response.defer(ephemeral=True)
        channel_id = interaction.channel_id
        async with active_games_lock:
            if channel_id not in active_games:
                await interaction.followup.send("No active game in this channel.", ephemeral=True)
                return
            game = active_games[channel_id]

        async with game.lock:
            # Ensure roles assigned; if not, assign roles to proceed
            if game.state == GameState.LOBBY:
                game.assign_roles()
            # Mark three missions as success and transition to assassination
            from .game import MissionResult
            successes = 0
            for i in range(len(game.missions)):
                if successes < 3:
                    game.missions[i] = MissionResult.SUCCESS
                    successes += 1
            game.state = GameState.ASSASSINATION
            # Ensure proposal/vote sequences do not interfere
            game.mission_results_processed_sequence = game.mission_vote_sequence

        # Post summary and prompt assassin via DM
        channel = bot.get_channel(channel_id)
        if channel:
            await channel.send(embed=create_game_embed(game), view=GameView(game))
        await send_assassination_interface(game)
        await interaction.followup.send("Game set to assassination phase (good completed 3 missions).", ephemeral=True)
        # Trigger AI immediately if the assassin is a bot
        await run_ai_players(game)

    @bot.tree.command(name="debug_become_assassin", description="[DEBUG] Swap your role with the current Assassin")
    async def debug_become_assassin(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        channel_id = interaction.channel_id
        async with active_games_lock:
            if channel_id not in active_games:
                await interaction.followup.send("No active game in this channel.", ephemeral=True)
                return
            game = active_games[channel_id]
        async with game.lock:
            if game.state == GameState.LOBBY:
                await interaction.followup.send("Game not started yet.", ephemeral=True)
                return
            invoker_id = interaction.user.id
            invoker_player = next((p for p in game.players if p.user_id == invoker_id), None)
            if not invoker_player:
                await interaction.followup.send("You are not part of this game.", ephemeral=True)
                return
            current_assassin = next((p for p in game.players if p.user_id == game.assassin_id), None)
            if not current_assassin:
                await interaction.followup.send("No assassin found in this game.", ephemeral=True)
                return
            if current_assassin.user_id == invoker_id:
                await interaction.followup.send("You are already the assassin.", ephemeral=True)
                return
            # Swap roles and teams
            invoker_role = invoker_player.role
            invoker_team = invoker_player.team
            invoker_player.role = "ASSASSIN"
            invoker_player.team = "evil"
            game.assassin_id = invoker_player.user_id
            current_assassin.role = invoker_role or "MINION"
            current_assassin.team = (invoker_team or "evil") if invoker_role else "evil"
        await interaction.followup.send("Role swapped. You are now the Assassin.", ephemeral=True)
    
    @bot.tree.command(name="debug_propose", description="[DEBUG] Propose a team using player names")
    async def debug_propose_team(interaction: discord.Interaction, 
                                players: str):
        """Debug command to propose a team using player names."""
        await interaction.response.defer(ephemeral=True)
        channel_id = interaction.channel_id
        
        if channel_id not in active_games:
            await interaction.followup.send("No active game in this channel!")
            return
        
        game = active_games[channel_id]
        
        if game.state != GameState.TEAM_PROPOSAL:
            await interaction.followup.send("It's not time for team proposals!")
            return
        
        if game.get_current_leader().user_id != interaction.user.id:
            await interaction.followup.send("You are not the current leader!")
            return
        
        # Parse player names from the input string
        player_names = [name.strip() for name in players.split(',')]
        
        # Find matching players
        team_user_ids = []
        team_names = []
        for name in player_names:
            player = next((p for p in game.players if p.username.lower() == name.lower()), None)
            if player:
                team_user_ids.append(player.user_id)
                team_names.append(player.username)
            else:
                await interaction.followup.send(f"Player '{name}' not found!")
                return
        
        async with game.lock:
            proposal_success = game.propose_team(interaction.user.id, team_user_ids)
            
        if proposal_success:
            # Create team voting embed
            embed = discord.Embed(
                title=f"Round {game.current_round} - Team Proposal",
                description=f"**{interaction.user.display_name}** proposes:\n{', '.join(team_names)}",
                color=discord.Color.gold()
            )
            
            await interaction.followup.send("Team proposed successfully.")

            view = TeamVoteView(game, bot)
            msg = await interaction.followup.send(embed=embed, view=view)
            try:
                msg_id = getattr(msg, 'id', None)
                if msg_id is not None:
                    async with game.lock:
                        game.active_team_vote_message_id = msg_id
            except Exception:
                pass
            
            await run_ai_players(game)
        else:
            await interaction.followup.send("Invalid team proposal! Check team size or if players are in the game.")
    
    @bot.tree.command(name="debug_show_players", description="[DEBUG] Show all players in the game")
    async def debug_show_players(interaction: discord.Interaction):
        """Debug command to show all players and their numbers."""
        await interaction.response.defer(ephemeral=True)
        channel_id = interaction.channel_id
        
        if channel_id not in active_games:
            await interaction.followup.send("No active game in this channel!", ephemeral=True)
            return
        
        game = active_games[channel_id]
        
        player_list = []
        for i, player in enumerate(game.players, 1):
            leader_indicator = "👑 " if i - 1 == game.current_leader_index else ""
            player_list.append(f"{i}. {leader_indicator}{player.username}")
        
        embed = discord.Embed(
            title="Players in Game",
            description="\n".join(player_list),
            color=discord.Color.blue()
        )
        
        await interaction.followup.send(embed=embed, ephemeral=True)



# Store active AI players by channel ID
active_ai_players: Dict[int, Dict[int, 'AIPlayer']] = {}
active_ai_players_lock = asyncio.Lock()


async def send_mission_votes(game: AvalonGame):
    """Send mission vote buttons to all players on the team."""
    # Guard against duplicate DM sends for the same mission voting sequence
    async with game.lock:
        current_sequence = game.mission_vote_sequence
        if game.mission_dm_sent_sequence == current_sequence:
            return
        game.mission_dm_sent_sequence = current_sequence

    channel = bot.get_channel(game.channel_id)
    if not channel or not hasattr(channel, 'guild'):
        logger.error(f"Could not find guild for game in channel {game.channel_id}")
        return
    guild = channel.guild

    for user_id in game.proposed_team:
        try:
            member = guild.get_member(user_id) or await guild.fetch_member(user_id)
            if member:
                view = MissionVoteView(game, user_id, bot)
                await member.send(f"**Round {game.current_round}** - You are on the mission team. Please vote:", view=view)
        except discord.NotFound:
            pass
        except discord.Forbidden:
            if channel:
                await channel.send(f"<@{user_id}>, I could not send you your mission vote. Please enable DMs from server members.")
    
    # Do not trigger AI here; the orchestrator handles it


async def send_proposal_interface(game: AvalonGame):
    """Send the team proposal interface to the current leader."""
    leader = game.get_current_leader()
    if leader.is_ai:
        return
    # Ensure we only prompt once per proposal phase
    async with game.lock:
        current_sequence = game.proposal_phase_sequence
        if game.proposal_prompted_sequence == current_sequence:
            return
        game.proposal_prompted_sequence = current_sequence

    try:
        member = bot.get_user(leader.user_id)
        if not member:
            guild = bot.get_channel(game.channel_id).guild
            member = await guild.fetch_member(leader.user_id)
        
        if member:
            view = ProposeTeamView(game, bot)
            team_size = game.get_mission_size()
            await member.send(
                f"You are the leader for **Round {game.current_round}**. Please select **{team_size}** players for the mission.",
                view=view
            )
    except discord.Forbidden:
        channel = bot.get_channel(game.channel_id)
        await channel.send(f"👑 <@{leader.user_id}>, it's your turn to propose a team, but I couldn't send you a DM. Please enable DMs from server members.")
    except Exception as e:
        logger.error(f"Failed to send proposal interface to {leader.username}: {e}")

async def send_assassination_interface(game: AvalonGame):
    """Send the assassination interface to the assassin."""
    assassin = next((p for p in game.players if p.role == "ASSASSIN"), None)
    if not assassin or assassin.is_ai:
        return

    # Ensure we only prompt once per assassination phase
    async with game.lock:
        if game.assassination_prompt_sent:
            return
        game.assassination_prompt_sent = True

    try:
        member = bot.get_user(assassin.user_id)
        if not member:
            guild = bot.get_channel(game.channel_id).guild
            member = await guild.fetch_member(assassin.user_id)
        
        if member:
            view = AssassinateView(game, bot)
            await member.send(
                "The Servants of Arthur have completed 3 missions! You must now assassinate Merlin to win.",
                view=view
            )
    except discord.Forbidden:
        channel = bot.get_channel(game.channel_id)
        await channel.send(f"🗡️ <@{assassin.user_id}>, it's time to assassinate, but I couldn't send you a DM. Please enable DMs from server members.")
    except Exception as e:
        logger.error(f"Failed to send assassination interface to {assassin.username}: {e}")


async def process_team_vote_results(game: AvalonGame):
    """Process and announce team vote results."""
    # Idempotency guard per team voting attempt
    async with game.lock:
        current_sequence = game.team_vote_sequence
        if game.team_results_processed_sequence == current_sequence:
            return
        # Only allow processing once all votes are in or state transitioned
        if game.state not in [GameState.MISSION, GameState.TEAM_PROPOSAL, GameState.FINISHED]:
            return
        game.team_results_processed_sequence = current_sequence

    # Remove the active voting message to prevent further clicks or confusion
    try:
        channel = bot.get_channel(game.channel_id)
        if channel and game.active_team_vote_message_id:
            try:
                message = await channel.fetch_message(game.active_team_vote_message_id)
                try:
                    await message.delete()
                except Exception:
                    # Fallback to disabling the view if delete is not permitted
                    try:
                        await message.edit(view=None)
                    except Exception:
                        pass
            except Exception:
                pass
        # Clear the tracked message id
        async with game.lock:
            game.active_team_vote_message_id = None
    except Exception:
        pass

    approvals = sum(1 for vote in game.team_votes.values() if vote)
    rejections = len(game.team_votes) - approvals
    
    # Create vote results embed (include mission team members)
    vote_embed = discord.Embed(
        title="Team Vote Results",
        description=f"**{approvals} Approve, {rejections} Reject**",
        color=discord.Color.green() if approvals > rejections else discord.Color.red()
    )

    # Add detailed per-player votes in separate lists
    try:
        approved_players = []
        rejected_players = []
        for player in game.players:
            vote_value = game.team_votes.get(player.user_id)
            if vote_value is True:
                approved_players.append(player.username)
            elif vote_value is False:
                rejected_players.append(player.username)
        
        if approved_players:
            vote_embed.add_field(name="👍 Approved", value="\n".join(approved_players), inline=True)
        if rejected_players:
            vote_embed.add_field(name="👎 Rejected", value="\n".join(rejected_players), inline=True)
    except Exception as e:
        logger.error(f"Error building vote breakdown: {e}")
    
    # Include mission team members recap
    try:
        team_names = [next(p.username for p in game.players if p.user_id == uid) for uid in game.proposed_team]
        if team_names:
            vote_embed.add_field(name="Mission Team", value=", ".join(team_names), inline=False)
    except Exception:
        pass

    if game.state == GameState.MISSION:
        vote_embed.add_field(name="Result", value="Team Approved! Starting mission...", inline=False)
    elif game.state == GameState.TEAM_PROPOSAL:
        vote_embed.add_field(name="Result", value="Team Rejected! Moving to next leader...", inline=False)
    elif game.state == GameState.FINISHED:
        vote_embed.add_field(name="Result", value="Too many rejections! Evil team wins!", inline=False)
    
    # Send the results
    channel = bot.get_channel(game.channel_id)
    if channel:
        await channel.send(embed=vote_embed)
        
        # Handle post-vote actions based on outcome
        if game.state == GameState.MISSION:
            # Team approved: send mission banner and start mission votes
            team_names = [next(p.username for p in game.players if p.user_id == uid) for uid in game.proposed_team]
            mission_banner = discord.Embed(
                title=f"🚀 Round {game.current_round} - Mission in Progress",
                description=f"**Mission Team:** {', '.join(team_names)}\n\n⏳ Team members are voting on the mission outcome via DM...",
                color=discord.Color.orange()
            )
            msg = await channel.send(embed=mission_banner)
            # Track mission in-progress banner to delete later
            async with game.lock:
                game.active_mission_banner_message_id = msg.id
            await send_mission_votes(game)
        elif game.state == GameState.TEAM_PROPOSAL:
            # Team rejected: show game summary
            await channel.send(embed=create_game_embed(game), view=GameView(game))
        elif game.state == GameState.FINISHED:
            await send_game_over_message(game, bot)
            await cleanup_game(game)
    
    # Trigger AI for the next phase
    await run_ai_players(game)


async def process_mission_vote_results(game: AvalonGame):
    """Process and announce mission vote results."""
    logger.info(f"Processing mission vote results (current_round: {game.current_round}, state: {game.state})")
    # Idempotency guard per mission voting attempt
    async with game.lock:
        current_sequence = game.mission_vote_sequence
        if game.mission_results_processed_sequence == current_sequence:
            return
        # Only allow processing once all votes are in or state transitioned
        if game.state not in [GameState.TEAM_PROPOSAL, GameState.ASSASSINATION, GameState.FINISHED]:
            # state should have transitioned in _process_mission_vote
            return
        game.mission_results_processed_sequence = current_sequence

    fails = sum(1 for vote in game.mission_votes.values() if not vote)
    successes = len(game.mission_votes) - fails
    
    # Determine which round just completed (account for state already being updated)
    completed_round = game.current_round if game.state == GameState.MISSION else game.current_round - 1
    
    # Determine if mission failed (1 fail normally, 2 fails for certain missions)
    from .config import TWO_FAIL_MISSIONS
    requires_two_fails = (
        len(game.players) in TWO_FAIL_MISSIONS and 
        (completed_round - 1) in TWO_FAIL_MISSIONS[len(game.players)]
    )
    mission_failed = fails >= (2 if requires_two_fails else 1)
    
    # Create mission results embed
    mission_embed = discord.Embed(
        title=f"Round {completed_round} - Mission Results",
        description=f"**{fails} Fail{'s' if fails != 1 else ''}, {successes} Success{'es' if successes != 1 else ''}**",
        color=discord.Color.red() if mission_failed else discord.Color.green()
    )
    
    # Add outcome/detail
    if game.state == GameState.FINISHED:
        winner = game.get_game_winner()
        mission_embed.add_field(name="Game Over!", value=f"The **{winner.upper()}** team wins!", inline=False)
    elif game.state == GameState.ASSASSINATION:
        mission_embed.add_field(name="Result", value="Mission Succeeded! The Assassin has a chance to win...", inline=False)
    else:
        result_text = "Mission Failed!" if mission_failed else "Mission Succeeded!"
        mission_embed.add_field(name="Result", value=f"{result_text} Moving to the next round.", inline=False)
        
    # Send the mission results
    channel = bot.get_channel(game.channel_id)
    if channel:
        logger.info(f"Sending mission results embed for round {completed_round}")
        # Remove the mission in-progress banner if present
        try:
            if game.active_mission_banner_message_id:
                try:
                    banner_msg = await channel.fetch_message(game.active_mission_banner_message_id)
                    await banner_msg.delete()
                except Exception:
                    try:
                        await banner_msg.edit(view=None)
                    except Exception:
                        pass
        finally:
            async with game.lock:
                game.active_mission_banner_message_id = None

        await channel.send(embed=mission_embed)
        
        # If moving to assassination, do NOT finish the game yet; prompt assassin via DM
        if game.state == GameState.ASSASSINATION:
            await channel.send(embed=create_game_embed(game), view=GameView(game))
            await send_assassination_interface(game)
        elif game.state == GameState.FINISHED:
            await send_game_over_message(game, bot)
            await cleanup_game(game)
        else:
            # Send updated game summary for next round
            logger.info(f"Sending game summary after mission results")
            await channel.send(embed=create_game_embed(game), view=GameView(game))
    else:
        logger.error(f"Could not find channel {game.channel_id} for mission results")
            
    # Trigger AI for the next phase
    await run_ai_players(game)


async def run_ai_players(game: AvalonGame):
    """Run the AI players' decisions."""
    async with active_ai_players_lock:
        if game.channel_id not in active_ai_players:
            return
    
    # Prevent race conditions and re-entrancy
    async with game.lock:
        if (game.state not in [GameState.TEAM_PROPOSAL, GameState.TEAM_VOTING, GameState.MISSION, GameState.ASSASSINATION] 
            or game.ai_running):
            return
        game.ai_running = True

    try:
        async with active_ai_players_lock:
            ai_players = dict(active_ai_players[game.channel_id])

        # Snapshot loop that can progress phases; re-check state after sleeps
        while True:
            state = game.state
            if state == GameState.TEAM_PROPOSAL:
                leader = game.get_current_leader()
                if not leader.is_ai:
                    await send_proposal_interface(game)
                    break

                # AI leader proposes a team
                await asyncio.sleep(1)
                async with game.lock:
                    if game.state != GameState.TEAM_PROPOSAL:
                        continue
                    success = False
                    proposed_team = []
                    team_size = game.get_mission_size()
                    other_players = [p.user_id for p in game.players if p.user_id != leader.user_id]
                    if len(other_players) >= team_size - 1:
                        proposed_team = random.sample(other_players, team_size - 1)
                        proposed_team.append(leader.user_id)
                        logger.debug(f"AI leader {leader.username} proposing team for round {game.current_round}")
                        success = game.propose_team(leader.user_id, proposed_team)
                if success:
                    team_names = [next(p.username for p in game.players if p.user_id == uid) for uid in proposed_team]
                    embed = discord.Embed(
                        title=f"Round {game.current_round} - Team Proposal",
                        description=f"**{leader.username}** proposes:\n{', '.join(team_names)}",
                        color=discord.Color.gold()
                    )
                    channel = bot.get_channel(game.channel_id)
                    if channel:
                        view = TeamVoteView(game, bot)
                        msg = await channel.send(embed=embed, view=view)
                        async with game.lock:
                            game.active_team_vote_message_id = msg.id
                # Continue to allow voting to proceed in the same orchestrator loop
                continue

            elif state == GameState.TEAM_VOTING:
                await asyncio.sleep(1)
                logger.debug(f"AI players voting on team. Current votes: {len(game.team_votes)}/{len(game.players)}")
                async with game.lock:
                    if game.state != GameState.TEAM_VOTING:
                        continue
                    should_process_any = False
                    for player in game.players:
                        if player.user_id in ai_players and player.user_id not in game.team_votes:
                            decision = ai_players[player.user_id].decide_team_proposal()
                            success, should_process = game.vote_team(player.user_id, decision)
                            if should_process:
                                should_process_any = True
                            vote_text = "approve" if decision else "reject"
                            logger.debug(f"AI player {player.username} voted: {vote_text}")
                    all_in = len(game.team_votes) == len(game.players)
                if all_in:
                    await process_team_vote_results(game)
                # Continue to the next phase
                continue

            elif state == GameState.MISSION:
                await asyncio.sleep(2)
                logger.debug(f"AI players voting on mission. Current votes: {len(game.mission_votes)}/{len(game.proposed_team)}")
                async with game.lock:
                    if game.state != GameState.MISSION:
                        continue
                    should_process_any = False
                    for player_id in list(game.proposed_team):
                        if player_id in ai_players and player_id not in game.mission_votes:
                            player = next(p for p in game.players if p.user_id == player_id)
                            decision = ai_players[player_id].decide_mission_vote()
                            success, should_process = game.vote_mission(player_id, decision)
                            if should_process:
                                should_process_any = True
                            vote_text = "success" if decision else "fail"
                            logger.debug(f"AI player {player.username} voted: {vote_text}")
                    all_in = len(game.mission_votes) == len(game.proposed_team)
                if all_in:
                    logger.info(f"All mission votes collected, processing results (current_round: {game.current_round}, state: {game.state})")
                    await process_mission_vote_results(game)
                # Continue to potential next phase
                continue

            elif state == GameState.ASSASSINATION:
                assassin_id = game.assassin_id
                if assassin_id in ai_players:
                    await asyncio.sleep(1)
                    async with game.lock:
                        if game.state != GameState.ASSASSINATION:
                            continue
                        target_id = ai_players[assassin_id].decide_assassination_target()
                        try:
                            assassin_name = next(p.username for p in game.players if p.user_id == assassin_id)
                            target_name = next(p.username for p in game.players if p.user_id == target_id)
                            logger.info(f"AI Assassin {assassin_name} targets {target_name} ({target_id})")
                        except Exception:
                            logger.info(f"AI Assassin {assassin_id} targets {target_id}")
                        success = game.assassinate(assassin_id, target_id)
                    if success:
                        # Announce the result publicly with role reveal
                        channel = bot.get_channel(game.channel_id)
                        if channel:
                            try:
                                guild = channel.guild if hasattr(channel, 'guild') else None
                                target_member = None
                                if guild:
                                    try:
                                        target_member = guild.get_member(target_id) or await guild.fetch_member(target_id)
                                    except discord.NotFound:
                                        target_member = None
                                # Determine role name
                                from .config import ROLES as ROLE_DEFS
                                target_player = next((p for p in game.players if p.user_id == target_id), None)
                                assassin_player = next((p for p in game.players if p.user_id == assassin_id), None)
                                role_name = ROLE_DEFS[target_player.role]["name"] if target_player and target_player.role else "Unknown"
                                assassin_display = assassin_player.username if assassin_player else str(assassin_id)
                                if game.is_assassination_successful(target_id):
                                    result = f"🗡️ {assassin_display} killed **{target_member.display_name if target_member else (target_player.username if target_player else str(target_id))}**, who was Merlin! The Minions of Mordred win!"
                                    color = discord.Color.red()
                                else:
                                    result = f"🛡️ {assassin_display} killed **{target_member.display_name if target_member else (target_player.username if target_player else str(target_id))}**, who was not Merlin. The Servants of Arthur win!"
                                    color = discord.Color.blue()
                                embed = discord.Embed(title="Assassination Result", description=result, color=color)
                                name_display = target_member.display_name if target_member else (target_player.username if target_player else str(target_id))
                                embed.add_field(name="Killed Player", value=f"{name_display} — {role_name}", inline=False)
                                embed.add_field(name="Assassin", value=assassin_display, inline=False)
                                await channel.send(embed=embed)
                            except Exception as e:
                                logger.error(f"Failed to announce AI assassination: {e}")
                        # Announce the game over
                        await send_game_over_message(game, bot)
                        await cleanup_game(game)
                else:
                    # Send DM to human assassin
                    await send_assassination_interface(game)
                break

            else:
                break
    finally:
        async with game.lock:
            game.ai_running = False


def run_bot():
    """Entry point to run the bot."""
    # Get bot token from environment variable
    bot_token = os.getenv('DISCORD_BOT_TOKEN')
    if not bot_token:
        logger.error("Please set DISCORD_BOT_TOKEN environment variable")
        exit(1)
    
    logger.info(f"Starting Avalon bot in {'DEBUG' if DEBUG_MODE else 'NORMAL'} mode")
    bot.run(bot_token)


if __name__ == "__main__":
    run_bot()