"""Discord UI components for The Resistance: Avalon bot."""

import logging
import discord
from typing import Dict
import asyncio
import random

from .game import AvalonGame, GameState, MissionResult
from .config import EMOJIS, ROLES, MISSION_SIZES, TWO_FAIL_MISSIONS

logger = logging.getLogger(__name__)


class JoinGameView(discord.ui.View):
    """View for joining/leaving the game lobby."""
    
    def __init__(self, game: AvalonGame, active_games: Dict[int, AvalonGame]):
        super().__init__(timeout=300)
        self.game = game
        self.active_games = active_games
    
    @discord.ui.button(label='Join Game', style=discord.ButtonStyle.primary, emoji='➕')
    async def join_game(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self.game.add_player(interaction.user.id, interaction.user.display_name):
            await interaction.response.edit_message(embed=create_lobby_embed(self.game), view=self)
        else:
            await interaction.response.send_message("Could not join the game (already in game or game is full).", ephemeral=True)
    
    @discord.ui.button(label='Leave Game', style=discord.ButtonStyle.secondary, emoji='➖')
    async def leave_game(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self.game.remove_player(interaction.user.id):
            await interaction.response.edit_message(embed=create_lobby_embed(self.game), view=self)
        else:
            await interaction.response.send_message("Could not leave the game.", ephemeral=True)
    
    @discord.ui.button(label='Start Game', style=discord.ButtonStyle.success, emoji='🎮')
    async def start_game(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()

        if interaction.user.id != self.game.host_id:
            await interaction.followup.send("Only the host can start the game.", ephemeral=True)
            return
        
        # Guard: only allow start from lobby, with valid player count
        if self.game.state != GameState.LOBBY or not self.game.can_start_game():
            await interaction.followup.send("Need 5-10 players to start the game.", ephemeral=True)
            return
        
        # Disable this view immediately to prevent double start clicks
        try:
            await interaction.message.edit(view=None)
        except Exception:
            pass

        # Assign roles and start the game
        try:
            async with self.game.lock:
                self.game.assign_roles()
        except Exception as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        
        # Send role information via DMs
        await send_role_dms(self.game, interaction.client)
        
        # Update the main message
        await interaction.edit_original_response(embed=create_game_embed(self.game), view=GameView(self.game))
        
        # Run AI players for the first turn if any
        from .bot import run_ai_players
        await run_ai_players(self.game)
    
    @discord.ui.button(label='Cancel Game', style=discord.ButtonStyle.danger, emoji='❌')
    async def cancel_game(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.game.host_id:
            await interaction.response.send_message("Only the host can cancel the game.", ephemeral=True)
            return

        from .bot import active_games_lock
        async with active_games_lock:
            if self.game.channel_id in self.active_games:
                del self.active_games[self.game.channel_id]
        
        await interaction.response.edit_message(content="Game cancelled.", embed=None, view=None)


class TeamVoteView(discord.ui.View):
    """View for voting on team proposals."""
    
    def __init__(self, game: AvalonGame, bot):
        # Do not auto-timeout; we'll delete this view/message when voting completes
        super().__init__(timeout=None)
        self.game = game
        self.bot = bot
        # Snapshot the current team vote sequence to ignore stale messages
        self.sequence = game.team_vote_sequence
        # Local per-user selection state (user_id -> decision True/False)
        self.selected_decisions: Dict[int, bool] = {}
        # Track per-user ephemeral selection message to delete if they change selection
        self.selection_ephemeral_msgs: Dict[int, discord.Message] = {}
    
    @discord.ui.button(label='Approve', style=discord.ButtonStyle.success, emoji='👍')
    async def approve_team(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            async with self.game.lock:
                if self.sequence != self.game.team_vote_sequence or self.game.state != GameState.TEAM_VOTING:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("This team vote is no longer active.", ephemeral=True)
                    return
                # Must be a player in this game to interact
                if interaction.user.id not in [p.user_id for p in self.game.players]:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("You are not part of this game.", ephemeral=True)
                    return
                # If already submitted, block reselection
                if interaction.user.id in self.game.team_votes:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("You have already submitted your vote.", ephemeral=True)
                    return
                # Save per-user selection
                self.selected_decisions[interaction.user.id] = True
            # Delete previous ephemeral selection view for this user, if any
            try:
                prev = self.selection_ephemeral_msgs.get(interaction.user.id)
                if prev:
                    await prev.delete()
            except Exception:
                pass
            # Send an ephemeral Submit button for this user only
            try:
                view = TeamSubmitEphemeralView(self.game, self.sequence, True)
                await interaction.response.send_message("Selected: Approve. Press Submit to confirm.", ephemeral=True, view=view)
                try:
                    msg = await interaction.original_response()
                    self.selection_ephemeral_msgs[interaction.user.id] = msg
                except Exception:
                    pass
            except discord.errors.InteractionResponded:
                try:
                    msg = await interaction.followup.send("Selected: Approve. Press Submit to confirm.", ephemeral=True, view=view)
                    self.selection_ephemeral_msgs[interaction.user.id] = msg
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Error in approve_team (select): {e}")
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message("An error occurred.", ephemeral=True)
                except:
                    pass
    
    @discord.ui.button(label='Reject', style=discord.ButtonStyle.danger, emoji='👎')
    async def reject_team(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            async with self.game.lock:
                if self.sequence != self.game.team_vote_sequence or self.game.state != GameState.TEAM_VOTING:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("This team vote is no longer active.", ephemeral=True)
                    return
                # Must be a player in this game to interact
                if interaction.user.id not in [p.user_id for p in self.game.players]:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("You are not part of this game.", ephemeral=True)
                    return
                # If already submitted, block reselection
                if interaction.user.id in self.game.team_votes:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("You have already submitted your vote.", ephemeral=True)
                    return
                # Save per-user selection
                self.selected_decisions[interaction.user.id] = False
            # Delete previous ephemeral selection view for this user, if any
            try:
                prev = self.selection_ephemeral_msgs.get(interaction.user.id)
                if prev:
                    await prev.delete()
            except Exception:
                pass
            # Send an ephemeral Submit button for this user only
            try:
                view = TeamSubmitEphemeralView(self.game, self.sequence, False)
                await interaction.response.send_message("Selected: Reject. Press Submit to confirm.", ephemeral=True, view=view)
                try:
                    msg = await interaction.original_response()
                    self.selection_ephemeral_msgs[interaction.user.id] = msg
                except Exception:
                    pass
            except discord.errors.InteractionResponded:
                try:
                    msg = await interaction.followup.send("Selected: Reject. Press Submit to confirm.", ephemeral=True, view=view)
                    self.selection_ephemeral_msgs[interaction.user.id] = msg
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Error in reject_team (select): {e}")
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message("An error occurred.", ephemeral=True)
                except:
                    pass

class TeamSubmitEphemeralView(discord.ui.View):
    """Ephemeral view shown to a single user to submit their selected vote."""
    def __init__(self, game: AvalonGame, sequence: int, decision: bool):
        # No timeout to avoid 'Interaction failed' for slow voters
        super().__init__(timeout=None)
        self.game = game
        self.sequence = sequence
        self.decision = decision

    @discord.ui.button(label='Submit Vote', style=discord.ButtonStyle.primary, emoji='📨')
    async def submit_vote(self, interaction: discord.Interaction, button: discord.ui.Button):
        from .bot import process_team_vote_results
        try:
            async with self.game.lock:
                if self.sequence != self.game.team_vote_sequence or self.game.state != GameState.TEAM_VOTING:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("This team vote is no longer active.", ephemeral=True)
                    return
                # Must be a player in this game to submit
                if interaction.user.id not in [p.user_id for p in self.game.players]:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("You are not part of this game.", ephemeral=True)
                    return
                # Prevent double-submission
                if interaction.user.id in self.game.team_votes:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("You have already submitted your vote.", ephemeral=True)
                    return
                success, should_process = self.game.vote_team(interaction.user.id, self.decision)

            if success:
                if not interaction.response.is_done():
                    await interaction.response.edit_message(content="Your vote has been submitted.", view=None)
                if should_process:
                    await process_team_vote_results(self.game)
            else:
                if not interaction.response.is_done():
                    await interaction.response.send_message("Could not record your vote.", ephemeral=True)
        except Exception as e:
            logger.error(f"Error in ephemeral submit_vote: {e}")
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message("An error occurred while submitting your vote.", ephemeral=True)
                except:
                    pass

class MissionVoteView(discord.ui.View):
    """View for mission voting (sent via DM)."""
    
    def __init__(self, game: AvalonGame, user_id: int, bot):
        # No timeout for slow voters
        super().__init__(timeout=None)
        self.game = game
        self.user_id = user_id
        self.bot = bot
        
        player = next((p for p in game.players if p.user_id == user_id), None)
        if not player or player.is_good():
            self.remove_item(self.fail_mission)
            
    @discord.ui.button(label='Success', style=discord.ButtonStyle.success, emoji='✅')
    async def success_mission(self, interaction: discord.Interaction, button: discord.ui.Button):
        from .bot import process_mission_vote_results
        
        try:
            # Acknowledge immediately to avoid client "interaction failed" banners
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer()
            except Exception:
                pass

            async with self.game.lock:
                success, should_process = self.game.vote_mission(self.user_id, True)
            
            if success:
                # Edit the original DM message to confirm and remove buttons
                try:
                    await interaction.message.edit(content="You voted for the mission to **succeed**.", view=None)
                except Exception:
                    pass
                # Process results if this was the final vote
                if should_process:
                    await process_mission_vote_results(self.game)
            else:
                try:
                    await interaction.followup.send("Could not record your vote.")
                except Exception:
                    pass
        except discord.errors.NotFound:
            logger.warning(f"Interaction NotFound for mission vote by user {interaction.user.display_name}")
            try:
                await interaction.followup.send("This mission vote is no longer active.")
            except Exception:
                pass
        except Exception as e:
            logger.error(f"Error in success_mission: {e}")
            try:
                await interaction.followup.send("An error occurred while processing your vote.")
            except Exception:
                pass
            
    @discord.ui.button(label='Fail', style=discord.ButtonStyle.danger, emoji='❌')
    async def fail_mission(self, interaction: discord.Interaction, button: discord.ui.Button):
        from .bot import process_mission_vote_results
        
        try:
            # Acknowledge immediately to avoid client "interaction failed" banners
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer()
            except Exception:
                pass

            async with self.game.lock:
                success, should_process = self.game.vote_mission(self.user_id, False)
            
            if success:
                # Edit the original DM message to confirm and remove buttons
                try:
                    await interaction.message.edit(content="You voted for the mission to **fail**.", view=None)
                except Exception:
                    pass
                # Process results if this was the final vote
                if should_process:
                    await process_mission_vote_results(self.game)
            else:
                try:
                    await interaction.followup.send("Could not record your vote.")
                except Exception:
                    pass
        except discord.errors.NotFound:
            logger.warning(f"Interaction NotFound for mission vote by user {interaction.user.display_name}")
            try:
                await interaction.followup.send("This mission vote is no longer active.")
            except Exception:
                pass
        except Exception as e:
            logger.error(f"Error in fail_mission: {e}")
            try:
                await interaction.followup.send("An error occurred while processing your vote.")
            except Exception:
                pass


class GameView(discord.ui.View):
    """Main game view (mostly displays current state)."""
    
    def __init__(self, game: AvalonGame):
        super().__init__(timeout=None)
        self.game = game


class PlayerSelectButton(discord.ui.Button):
    """A button representing a player that can be selected."""
    def __init__(self, player):
        super().__init__(label=player.username, style=discord.ButtonStyle.secondary, custom_id=f"player_{player.user_id}")
        self.player_id = player.user_id

    async def callback(self, interaction: discord.Interaction):
        # The parent view will handle the logic
        await self.view.handle_player_selection(self, interaction)

class ProposeTeamView(discord.ui.View):
    """View for the leader to propose a team using interactive buttons."""
    def __init__(self, game: AvalonGame, bot):
        super().__init__(timeout=180)
        self.game = game
        self.bot = bot
        self.team_size = self.game.get_mission_size()
        self.selected_players = set()

        # Add player buttons
        for player in self.game.players:
            self.add_item(PlayerSelectButton(player))

        # Add submit button
        self.submit_button = discord.ui.Button(label="Propose Team", style=discord.ButtonStyle.primary, custom_id="submit", disabled=True)
        self.submit_button.callback = self.on_submit
        self.add_item(self.submit_button)

    def _update_ui(self):
        """Update button styles and submit button state based on selections."""
        for item in self.children:
            if isinstance(item, PlayerSelectButton):
                item.style = discord.ButtonStyle.success if item.player_id in self.selected_players else discord.ButtonStyle.secondary
        
        self.submit_button.disabled = len(self.selected_players) != self.team_size
        self.submit_button.label = f"Propose Team ({len(self.selected_players)}/{self.team_size})"

    async def handle_player_selection(self, button: PlayerSelectButton, interaction: discord.Interaction):
        """Handle a click on a player button."""
        if button.player_id in self.selected_players:
            self.selected_players.remove(button.player_id)
        elif len(self.selected_players) < self.team_size:
            self.selected_players.add(button.player_id)
        else:
            await interaction.response.send_message(f"You can only select {self.team_size} players.", ephemeral=True, delete_after=5)
            return
        
        self._update_ui()
        await interaction.response.edit_message(view=self)

    async def on_submit(self, interaction: discord.Interaction):
        """Handle the submission of the proposed team."""
        await interaction.response.defer()
        
        team_user_ids = list(self.selected_players)
        await interaction.message.edit(content="You have proposed the team.", view=None)

        from .bot import TeamVoteView, run_ai_players
        
        channel = self.bot.get_channel(self.game.channel_id)
        async with self.game.lock:
            proposal_success = self.game.propose_team(interaction.user.id, team_user_ids)
            
        if proposal_success:
            team_names = [p.username for p in self.game.players if p.user_id in team_user_ids]
            embed = discord.Embed(
                title=f"Round {self.game.current_round} - Team Proposal",
                description=f"**{interaction.user.display_name}** proposes:\n{', '.join(team_names)}",
                color=discord.Color.gold()
            )
            view = TeamVoteView(self.game, self.bot)
            msg = await channel.send(embed=embed, view=view)
            # Track the active vote message id so we can disable it when voting completes
            async with self.game.lock:
                self.game.active_team_vote_message_id = msg.id
            # Now trigger AI voting
            await run_ai_players(self.game)
        else:
            await interaction.followup.send("Invalid team proposal!", ephemeral=True)

class AssassinateView(discord.ui.View):
    """View for the Assassin to choose a target using interactive buttons."""
    def __init__(self, game: AvalonGame, bot):
        # No timeout for slow assassins
        super().__init__(timeout=None)
        self.game = game
        self.bot = bot
        self.selected_target = None

        for player in self.game.players:
            if player.is_good():
                self.add_item(PlayerSelectButton(player))

        self.submit_button = discord.ui.Button(label="Assassinate", style=discord.ButtonStyle.danger, custom_id="submit", disabled=True)
        self.submit_button.callback = self.on_submit
        self.add_item(self.submit_button)

    def _update_ui(self):
        """Update button styles and submit button state."""
        for item in self.children:
            if isinstance(item, PlayerSelectButton):
                item.style = discord.ButtonStyle.danger if item.player_id == self.selected_target else discord.ButtonStyle.secondary
        
        self.submit_button.disabled = self.selected_target is None

    async def handle_player_selection(self, button: PlayerSelectButton, interaction: discord.Interaction):
        """Handle a click on a player button."""
        self.selected_target = button.player_id if self.selected_target != button.player_id else None
        self._update_ui()
        await interaction.response.edit_message(view=self)

    async def on_submit(self, interaction: discord.Interaction):
        """Handle the submission of the assassination target."""
        await interaction.response.defer()
        
        target_id = self.selected_target
        # Determine display for target, supporting AI players that are not Discord members
        target_player = next((p for p in self.game.players if p.user_id == target_id), None)
        target_member = None
        if not (target_player and target_player.is_ai):
            try:
                channel = self.bot.get_channel(self.game.channel_id)
                guild = channel.guild if channel and hasattr(channel, "guild") else None
                if guild:
                    target_member = guild.get_member(target_id) or await guild.fetch_member(target_id)
            except discord.NotFound:
                target_member = None
            except Exception:
                target_member = None
        target_display = target_member.display_name if target_member else (target_player.username if target_player else str(target_id))

        await interaction.message.edit(content=f"You have chosen to assassinate **{target_display}**.", view=None)

        from .bot import send_game_over_message, cleanup_game
        
        channel = self.bot.get_channel(self.game.channel_id)
        async with self.game.lock:
            assassinated = self.game.assassinate(interaction.user.id, target_id)
        if assassinated:
            if self.game.is_assassination_successful(target_id):
                result = f"🗡️ **{target_display}** was Merlin! The Minions of Mordred win!"
                color = discord.Color.red()
            else:
                result = f"🛡️ **{target_display}** was not Merlin! The Servants of Arthur win!"
                color = discord.Color.blue()
            
            # Reveal killed player's role
            target_player = target_player or next((p for p in self.game.players if p.user_id == target_id), None)
            role_name = ROLES[target_player.role]["name"] if target_player and target_player.role else "Unknown"

            embed = discord.Embed(title="Assassination Result", description=result, color=color)
            embed.add_field(name="Killed Player", value=f"{target_display} — {role_name}", inline=False)
            await channel.send(embed=embed)
            
            await send_game_over_message(self.game, self.bot)
            await cleanup_game(self.game)


def create_lobby_embed(game: AvalonGame) -> discord.Embed:
    """Create the lobby embed."""
    embed = discord.Embed(
        title="🏰 The Resistance: Avalon",
        description="A new game of Avalon is starting!",
        color=discord.Color.blue()
    )
    
    player_list = "\n".join([f"{i+1}. {p.username}" for i, p in enumerate(game.players)])
    if not player_list:
        player_list = "*No players yet*"
    
    embed.add_field(
        name=f"Players ({len(game.players)}/10)",
        value=player_list,
        inline=False
    )
    
    embed.add_field(
        name="How to Play",
        value="• 5-10 players needed\n• Good team must complete 3 missions\n• Evil team tries to sabotage missions\n• If good team succeeds, Assassin gets to guess Merlin",
        inline=False
    )
    
    if game.can_start_game():
        embed.color = discord.Color.green()
        embed.set_footer(text="Ready to start! Host can begin the game.")
    else:
        embed.set_footer(text=f"Need {5 - len(game.players)} more players to start.")
    
    return embed


def create_game_embed(game: AvalonGame) -> discord.Embed:
    """Create the main game state embed."""
    embed = discord.Embed(
        title="🏰 The Resistance: Avalon",
        color=discord.Color.blue()
    )
    
    # Players list
    player_list = []
    for i, player in enumerate(game.players):
        crown = EMOJIS["crown"] if i == game.current_leader_index else ""
        player_list.append(f"{crown} {player.username}")
    
    embed.add_field(
        name=f"Players ({len(game.players)})",
        value="\n".join(player_list),
        inline=True
    )
    
    # Mission track
    mission_track = []
    player_count = len(game.players)
    mission_sizes = MISSION_SIZES.get(player_count, [])
    two_fail_rounds = TWO_FAIL_MISSIONS.get(player_count, [])
    
    for i, mission in enumerate(game.missions):
        size_info = f"({mission_sizes[i]} players)"
        fail_condition = " (2 fails required)" if i in two_fail_rounds else ""
        
        if mission == MissionResult.SUCCESS:
            mission_track.append(f"{i+1}: {EMOJIS['mission_success']} {size_info}{fail_condition}")
        elif mission == MissionResult.FAIL:
            mission_track.append(f"{i+1}: {EMOJIS['mission_fail']} {size_info}{fail_condition}")
        else:
            mission_track.append(f"{i+1}: {EMOJIS['pending']} {size_info}{fail_condition}")
    
    embed.add_field(
        name="Mission Track",
        value="\n".join(mission_track),
        inline=True
    )
    
    # Vote track
    vote_track_display = "🔴" * game.vote_track + "⚪" * (5 - game.vote_track)
    embed.add_field(
        name="Vote Track",
        value=vote_track_display,
        inline=True
    )
    
    # Game setup (roles overview) shown every time
    good_count = sum(1 for p in game.players if p.team == "good")
    evil_count = sum(1 for p in game.players if p.team == "evil")
    
    has_merlin = any(p.role == "MERLIN" for p in game.players)
    has_percival = any(p.role == "PERCIVAL" for p in game.players)
    servants = sum(1 for p in game.players if p.role == "SERVANT")
    
    has_assassin = any(p.role == "ASSASSIN" for p in game.players)
    has_morgana = any(p.role == "MORGANA" for p in game.players)
    has_mordred = any(p.role == "MORDRED" for p in game.players)
    minions = sum(1 for p in game.players if p.role == "MINION")
    
    setup_lines = [
        f"Good: {good_count}"
    ]
    if has_merlin:
        setup_lines.append("- Merlin — sees evil (except Mordred)")
    if has_percival:
        setup_lines.append("- Percival — sees Merlin/Morgana")
    if servants:
        setup_lines.append(f"- Servant ×{servants}")
    
    setup_lines.append("")
    setup_lines.append(f"Evil: {evil_count}")
    if has_assassin:
        setup_lines.append("- Assassin — kills Merlin")
    if has_morgana:
        setup_lines.append("- Morgana — appears as Merlin")
    if has_mordred:
        setup_lines.append("- Mordred — hidden from Merlin")
    if minions:
        setup_lines.append(f"- Minion ×{minions}")
    
    embed.add_field(
        name="Game Setup",
        value="\n".join(setup_lines),
        inline=False
    )
    
    # Current phase
    if game.state == GameState.TEAM_PROPOSAL:
        leader = game.get_current_leader()
        team_size = game.get_mission_size()
        embed.add_field(
            name=f"Round {game.current_round} - Team Proposal",
            value=f"{EMOJIS['crown']} **{leader.username}** must propose a team of **{team_size}** players.\nThe leader will receive a DM with buttons to select the team.",
            inline=False
        )
    elif game.state == GameState.TEAM_VOTING:
        team_names = [next(p.username for p in game.players if p.user_id == uid) for uid in game.proposed_team]
        embed.add_field(
            name=f"Round {game.current_round} - Team Vote",
            value=f"**Proposed Team:** {', '.join(team_names)}\nAll players vote to approve or reject this team.",
            inline=False
        )
    elif game.state == GameState.MISSION:
        team_names = [next(p.username for p in game.players if p.user_id == uid) for uid in game.proposed_team]
        embed.add_field(
            name=f"Round {game.current_round} - Mission",
            value=f"**Mission Team:** {', '.join(team_names)}\nTeam members are voting on the mission outcome via DM.",
            inline=False
        )
    elif game.state == GameState.ASSASSINATION:
        embed.add_field(
            name="Assassination Phase",
            value="The good team completed 3 missions! The Assassin must now guess who Merlin is.\nThe Assassin will receive a DM to choose a target.",
            inline=False
        )
    
    return embed


def create_role_embed(role_info: dict) -> discord.Embed:
    """Create a role information embed."""
    role_name = ROLES[role_info["role"]]["name"]
    team_color = discord.Color.blue() if role_info["team"] == "good" else discord.Color.red()
    
    embed = discord.Embed(
        title=f"Your Role: {role_name}",
        description=role_info["description"],
        color=team_color
    )
    
    if "known_evil" in role_info:
        embed.add_field(
            name="Known Minions of Mordred",
            value="\n".join(role_info["known_evil"]) if role_info["known_evil"] else "*None visible*",
            inline=False
        )
    
    if "merlin_morgana" in role_info:
        embed.add_field(
            name="Merlin and Morgana",
            value="\n".join(role_info["merlin_morgana"]),
            inline=False
        )
    
    if "evil_teammates" in role_info:
        embed.add_field(
            name="Your Fellow Minions",
            value="\n".join(role_info["evil_teammates"]) if role_info["evil_teammates"] else "*You are alone*",
            inline=False
        )
    
    return embed


async def send_role_dms(game: AvalonGame, bot):
    """Send role information to all players via DM."""
    from .bot import DEBUG_MODE
    
    logger.debug(f"Sending role DMs for game in channel {game.channel_id}")

    if DEBUG_MODE:
        roles_info = "--- Player Roles (Debug) ---\n"
        for p in game.players:
            roles_info += f"- {p.username}: {p.role}\n"
        roles_info += "--------------------------"
        logger.info(roles_info)

    dm_failures = []
    successful_dms = 0
    
    channel = bot.get_channel(game.channel_id)
    if not channel or not hasattr(channel, 'guild'):
        logger.error(f"Could not find guild for game in channel {game.channel_id}")
        return
    guild = channel.guild

    for player in game.players:
        # Don't try to send DMs to AI players
        if player.is_ai:
            logger.debug(f"Skipping DM for AI player {player.username} (ID: {player.user_id})")
            continue
            
        try:
            logger.debug(f"Attempting to send role DM to {player.username} (ID: {player.user_id})")
            member = guild.get_member(player.user_id) or await guild.fetch_member(player.user_id)
            if member:
                role_info = game.get_role_info_for_player(player.user_id)
                if not role_info:
                    logger.error(f"No role info found for {player.username}")
                    continue
                    
                embed = create_role_embed(role_info)
                await member.send(embed=embed)
                logger.info(f"✅ Successfully sent role DM to {player.username}")
                successful_dms += 1
            else:
                logger.error(f"Could not fetch member object for {player.username} ({player.user_id}) in guild {guild.id}")
                dm_failures.append(player)
        except discord.Forbidden as e:
            logger.warning(f"❌ Cannot send DM to {player.username} ({player.user_id}): DMs disabled or not allowed. Error: {e}")
            dm_failures.append(player)
        except discord.HTTPException as e:
            logger.error(f"❌ HTTP error sending DM to {player.username} ({player.user_id}): {e}")
            dm_failures.append(player)
        except Exception as e:
            logger.error(f"❌ Unexpected error sending DM to {player.username} ({player.user_id}): {e}")
            dm_failures.append(player)
    
    # Report results and handle failures
    logger.info(f"DM Results: {successful_dms}/{len([p for p in game.players if p.user_id <= 900000])} successful")
    
    if dm_failures:
        # Notify in channel about failed DMs and suggest /role fallback
        channel = bot.get_channel(game.channel_id)
        if channel:
            failed_mentions = [f"<@{p.user_id}>" for p in dm_failures]
            await channel.send(
                f"⚠️ Could not send role information via DM to: {', '.join(failed_mentions)}\n"
                f"Please enable DMs from server members to receive your role."
            )


async def send_game_over_message(game: AvalonGame, bot):
    """Send the game over message."""
    channel = bot.get_channel(game.channel_id)
    if not channel:
        return
    
    winner = game.get_game_winner()
    
    embed = discord.Embed(title="🏰 Game Over!")
    
    if winner == "good":
        embed.color = discord.Color.blue()
        embed.description = "**The Servants of Arthur have won!**"
    else:
        embed.color = discord.Color.red()
        embed.description = "**The Minions of Mordred have won!**"
    
    # Show all roles
    role_reveal = []
    for player in game.players:
        role_name = ROLES[player.role]["name"]
        team_emoji = "🔵" if player.team == "good" else "🔴"
        role_reveal.append(f"{team_emoji} **{player.username}**: {role_name}")
    
    embed.add_field(
        name="Role Reveal",
        value="\n".join(role_reveal),
        inline=False
    )
    
    await channel.send(embed=embed)


async def send_roles_banner(game: AvalonGame, bot):
    """Post a one-time banner listing roles and team counts for the game."""
    # Ensure one-time posting per game
    async with game.lock:
        if game.roles_banner_sent:
            return
        game.roles_banner_sent = True

        # Snapshot role assignment while holding the lock
        players_snapshot = list(game.players)

    channel = bot.get_channel(game.channel_id)
    if not channel:
        return

    # Count teams
    good_count = sum(1 for p in players_snapshot if p.team == "good")
    evil_count = sum(1 for p in players_snapshot if p.team == "evil")

    # Build role list
    role_names = []
    for p in players_snapshot:
        if p.role:
            role_names.append(ROLES[p.role]["name"])
    role_names.sort()

    embed = discord.Embed(
        title="Game Setup",
        description=f"Good: {good_count} • Evil: {evil_count}",
        color=discord.Color.purple()
    )
    if role_names:
        embed.add_field(name="Roles in Play", value=", ".join(role_names), inline=False)

    await channel.send(embed=embed)