# 04 — Acceptance scenarios

Owner-readable Gherkin from the Phase 2 example mapping: per feature one happy
path, two edge cases, one failure. The reserved `## runtime` section carries
one scenario per retained rt./ops./sec. node.

## feat.lobby

Scenario: host opens a lobby and starts a game
  Given a channel with no active game
  When @ana runs the create command choosing the great-dalmuti variant
  And @ben, @cleo and @dev join
  And @ana starts the game
  Then seats are assigned in join order and round one begins dealing
  [test: tests/test_gate_dom_lobby_dispatch.py::test_host_start_returns_a_started_state_with_announcement]
  [test: tests/test_gate_dom_lobby_dispatch.py::test_deal_new_game_leader_is_a_random_valid_seat_and_shape_matches]

Scenario: start below the minimum player count (edge)
  Given an open great-dalmuti lobby with 2 joined players
  When the host starts the game
  Then the start is rejected naming the minimum player count
  And the lobby remains open
  [test: tests/test_gate_dom_lobby_dispatch.py::test_start_below_minimum_is_rejected_naming_the_minimum]

Scenario: duplicate join is a no-op (edge)
  Given an open lobby that @ben has already joined
  When @ben joins again
  Then @ben still holds exactly one seat
  And @ben receives an informational reply
  And the channel is announced nothing, the refusal being @ben's alone
  [test: tests/test_gate_dom_lobby.py::test_lobby_transitions_and_rejections]
  [test: tests/test_dispatch_lobby_announcements.py::test_a_refused_join_announces_nothing]

Scenario: the channel is told a table is forming (edge)
  Given a channel where @ana has created a game
  When @ben joins
  Then the channel is publicly told @ben took a seat, with the seated count
  And while the table is short of the start minimum the count names the shortfall
  And the game's creation was itself announced to the channel, naming the `join` verb
  [test: tests/test_dispatch_lobby_announcements.py::test_create_announces_the_new_game_to_the_channel]
  [test: tests/test_dispatch_lobby_announcements.py::test_join_announces_the_joiner_and_names_the_start_minimum]
  [test: tests/test_dispatch_lobby_announcements.py::test_join_below_the_minimum_names_the_shortfall]
  [test: tests/test_gate_dom_lobby.py::test_a_duplicate_join_is_denied_by_name]

Scenario: non-host attempts to start (failure)
  Given an open lobby created by @ana with enough players
  When @cleo runs the start command
  Then the command is denied naming the required host role
  And the lobby remains open
  [test: tests/test_gate_dom_lobby_dispatch.py::test_non_host_start_is_rejected]

## feat.play

Scenario: a player beats the pile and the turn advances
  Given it is @ben's turn with three 9s on the pile
  And @ben holds three 8s
  When @ben plays three 8s
  Then the play is accepted and @ben's hand loses the played cards
  And the turn pointer advances to the next active seat
  [test: tests/test_gate_dom_trick_cycle.py::test_transition_and_rejection_tables]
  [test: tests/test_gate_dom_trick_cycle.py::test_apply_play_reports_the_post_play_hand]

Scenario: a passed player is offered the turn again in the same trick (edge)
  Given @ben plays three 8s and @cleo passes
  And @dev then plays three 6s
  When the turn comes round to @cleo again
  Then @cleo is offered the turn and may play on the pile
  And the trick ends only once every player holding cards passes consecutively
  [test: tests/test_gate_dom_trick_cycle.py::test_passed_player_is_offered_the_turn_again]

Scenario: a player empties their hand and goes out (edge)
  Given @dev holds exactly the cards of a legal play
  When @dev plays them
  Then @dev is appended to the round's finish order
  And @dev takes no further part in the round
  [test: tests/test_e2e_trick_edges.py::test_going_out_records_finish_order_and_game_continues]

Scenario: a set completed by a wild is counted at its real size (edge)
  Given @ben answers a pile of five with four 9s and a Jester
  When the trick is recapped
  Then the recap names the play at five cards, the size the pile was set to
  And the recap and the pile agree
  [test: tests/test_wilds_in_recap.py::test_the_recap_names_the_wild_a_set_was_completed_with]
  [test: tests/test_wilds_in_recap.py::test_the_recap_and_the_pile_account_for_the_same_cards]

Scenario: the recap reads in the order the round happened (happy)
  Given @ben returns to a window spanning three tricks
  When the recap is delivered before @ben's prompt
  Then each trick is its own labelled block, oldest at the top
  And each row inside a block is its own line
  And the trick @ben is being asked to answer is the last block
  [test: tests/test_turn_recap.py::test_each_trick_gets_its_own_numbered_line_oldest_first]

Scenario: an incomplete window marks each elision at its own end (edge)
  Given the delivery cap dropped plays newer than @ben's window
  When the recap is delivered
  Then the dropped rows are named after the newest visible trick
  And the trick holding @ben's own last turn still heads the recap, the cap having dropped only newer rows
  And where the message budget elides as well, it drops whole tricks oldest first — the marked one included — and prints their count in their place
  And a trick that alone exceeds the budget keeps its label and its newest rows
  [test: tests/test_turn_recap.py::test_a_capped_window_keeps_the_marker_and_marks_the_elision]
  [test: tests/test_turn_recap.py::test_an_over_budget_recap_elides_oldest_tricks_with_a_named_count]
  [test: tests/test_turn_recap.py::test_a_lone_trick_over_the_budget_is_fitted_by_its_own_rows]

Scenario: a pass the table made reads as an ordinary pass (edge)
  Given the cascade passed for @cleo, who held no legal reply
  And @ben chose to pass in the same trick
  When @dev's recap is delivered
  Then @cleo's skip and @ben's pass read alike, naming neither as automatic
  And @dev's recap never reports that @cleo held no legal reply
  And @cleo's own recap still names the skip the table made for them
  [test: tests/test_turn_recap.py::test_another_seats_skip_is_indistinguishable_from_a_pass]
  [test: tests/test_turn_recap.py::test_the_recap_tells_you_when_the_table_passed_for_you]

Scenario: a play naming cards not held is rejected (failure)
  Given @cleo holds no 4s
  When @cleo submits a play of two 4s
  Then the play is rejected naming the failing condition
  And the game state is unchanged
  [test: tests/test_gate_dom_play_validation.py::test_acceptance_implies_the_hand_holds_the_cards]
  [test: tests/test_gate_dom_play_validation.py::test_a_rejection_names_the_condition_and_its_clause]

## feat.variants

Scenario: the great-dalmuti deck is built exactly
  Given the great-dalmuti variant
  When a deck is constructed
  Then it contains r copies of rank r for r in 1 through 12 and 2 Jesters
  And it totals 80 cards
  [test: tests/test_gate_dom_deck.py::test_deck_composition_matches_digest]

Scenario: rank power runs opposite between variants (edge)
  Given a great-dalmuti game and a president game
  Then in great-dalmuti a lower rank number beats a higher one
  And in president a higher card rank beats a lower one
  [test: tests/test_gate_dom_rank_ordering.py::test_direction_matches_the_digest_declaration]

Scenario: a player asks which rules are in force (edge)
  Given an active president game
  When a player runs the rules command
  Then the vendored digest for that variant is returned with its clause ids
  [test: tests/test_gate_dom_rules_digest.py::test_rules_command_returns_the_digest_in_force]
  [test: tests/test_gate_dom_rules_digest.py::test_the_rules_verb_dispatches_to_the_digest_in_force]

Scenario: President cards are named by their faces, never their ranks (edge)
  Given an active president game
  Then every surface names a card by its face — 3 through 10, then J, Q, K, A, 2
  And a player may type that face back and reach the card they meant
  And the disclosure check catches a leaked face as it would catch its number
  [test: tests/test_rank_labels.py::test_president_ranks_render_as_card_faces]
  [test: tests/test_rank_labels.py::test_a_typed_face_resolves_to_its_internal_rank]
  [test: tests/test_president_faces.py::test_a_typed_face_and_its_internal_number_are_one_command]
  [test: tests/test_president_faces_seam.py::test_no_surface_of_an_president_game_shows_an_internal_rank]
  [test: tests/test_president_faces.py::test_a_leaked_deuce_is_caught_by_its_face_not_its_number]

Scenario: an unknown variant is refused (failure)
  When a player creates a game naming a variant that is not registered
  Then creation is rejected listing the supported variants
  [test: tests/test_gate_dom_variant_registry.py::test_unknown_variant_is_rejected_listing_supported]
  [test: tests/test_gate_dom_variant_registry.py::test_creating_a_game_with_an_unknown_variant_is_refused]

## feat.rounds

Scenario: a round completes and roles are reassigned
  Given a round in which players finished in the order @dev, @ben, @ana, @cleo
  When the last card is played
  Then @dev takes the highest role and @cleo the lowest for the next round
  And seats are ordered by role
  [test: tests/test_gate_dom_role_assignment.py::test_finish_order_maps_to_roles_per_player_count]

Scenario: taxation exchanges cards between the ends of the hierarchy (edge)
  Given a new round with an established hierarchy
  When taxation runs
  Then the lowest role surrenders their required best cards to the highest role
  And the highest role returns freely chosen cards
  And every card in play is conserved
  [test: tests/test_gate_dom_taxation.py::test_exchange_is_atomic_and_conserves_cards]
  [test: tests/test_gate_dom_taxation.py::test_the_lowest_role_surrenders_its_best_cards]

Scenario: the first round has no hierarchy (edge)
  Given a game whose first round is beginning
  When the round starts
  Then taxation is skipped
  And seat order is the join order
  [test: tests/test_gate_dom_round_lifecycle.py::test_first_round_skips_taxation]
  [test: tests/test_gate_dom_lobby_dispatch.py::test_deal_new_game_leader_is_a_random_valid_seat_and_shape_matches]

Scenario: a chooser sends both owed cards in one typed command (edge)
  Given @ana owes two taxation returns and reads her picker in a direct message
  When @ana names both ranks and her game in one tax command
  Then both cards move as two engine picks inside a single commit
  And only @ana's picker is re-issued, because only her remaining count changed
  [test: tests/test_typed_taxation.py::test_both_adapters_read_two_ranks]
  [test: tests/test_typed_taxation.py::test_two_ranks_apply_as_two_engine_picks_in_one_commit]
  [test: tests/test_typed_taxation.py::test_a_pick_re_prompts_only_the_seat_whose_count_changed]

Scenario: a taxation transfer fails midway (failure)
  Given taxation is applying transfers
  When one transfer cannot be applied
  Then all transfers in that exchange are rolled back
  And every hand is restored to its pre-exchange contents
  [test: tests/test_gate_dom_taxation.py::test_failure_at_each_step_compensates_to_the_pre_exchange_state]

Scenario: a greater revolution reverses the hierarchy and taxation is cancelled
  Given a new round in which the Greater Peon is dealt both Jesters
  When the Greater Peon declares a revolution
  Then taxation is cancelled and no card moves between any Peon and any Dalmuti
  And the hierarchy reverses so the former Greater Peon leads as the new Greater Dalmuti
  [test: tests/test_dispatch_revolution.py::test_a_greater_peons_declaration_makes_the_former_greater_peon_lead]

Scenario: a non-Greater-Peon revolution cancels taxation without reversing the order (edge)
  Given a new round in which a player other than the Greater Peon is dealt both Jesters
  When that player declares a revolution
  Then taxation is cancelled
  And the hierarchy and the leader are unchanged
  [test: tests/test_dispatch_revolution.py::test_an_ordinary_declaration_cancels_taxation_without_moving_the_lead]

Scenario: declining a revolution is final for the deal (edge)
  Given a player dealt both Jesters
  When that player declines the revolution
  Then taxation runs and the exchange moves cards
  And a further revolution attempt from the same holder in the same deal is refused
  [test: tests/test_dispatch_revolution.py::test_declining_is_final_for_the_deal]

Scenario: a player without both jesters cannot declare a revolution (failure)
  Given a seated player who was not dealt both Jesters
  When that player attempts to declare a revolution
  Then the declaration is refused
  And the deal proceeds unaffected
  [test: tests/test_dispatch_revolution.py::test_a_player_without_both_jesters_cannot_declare]

## feat.pacing

Scenario: the player whose turn it is is notified privately
  Given the turn pointer moves to @eli's seat
  Then @eli receives exactly one private turn prompt
  And the prompt shows the pile and @eli's legal plays
  [test: tests/test_gate_dom_notifications.py::test_one_notification_per_pointer_move]
  [test: tests/test_gate_dom_rendering.py::test_turn_prompt_shows_the_pile_and_legal_plays]

Scenario: a reminder is issued at most once per interval (edge)
  Given @eli has not acted for one reminder interval
  When the scheduler ticks twice within that interval
  Then @eli receives exactly one reminder
  [test: tests/test_reminder_delivery.py::test_at_most_one_reminder_per_interval_across_two_ticks]

Scenario: the process was down when an action came due (edge)
  Given a stall deadline passed while the service was restarting
  When the scheduler next ticks
  Then the due auto-action is still taken
  [test: tests/test_gate_dom_scheduler.py::test_first_tick_after_startup_processes_all_overdue]

Scenario: a round paused on its exchange runs on the window's own clocks (edge)
  Given a round paused on taxation returns nobody has sent
  When the window's reminder interval passes
  Then every still-owing seat is re-prompted privately at the window's mark
  And the exchange settles on the digest default at the window's threshold
  And the turn and lobby clocks are unchanged
  [test: tests/test_gate_dom_reminders.py::test_a_window_reminder_reaches_the_owing_seats_at_the_window_mark]
  [test: tests/test_gate_dom_stall_handling.py::test_a_window_defaults_at_its_own_threshold_not_the_turn_one]
  [test: tests/test_gate_dom_reminders.py::test_the_window_pacing_leaves_the_turn_and_lobby_clocks_alone]

Scenario: a stalled player is passed for, never played for (failure)
  Given @eli has not acted past the stall threshold during a trick
  When the stall handler runs
  Then @eli is passed on their behalf and the table is told
  And no card is played from @eli's hand
  [test: tests/test_gate_dom_stall_handling.py::test_auto_pass_announces_to_the_table]
  [test: tests/test_gate_dom_stall_handling.py::test_the_stall_handler_never_plays_a_card_for_a_player]

## feat.recovery

Scenario: a player whose turn prompt is gone asks where the game stands
  Given @eli's turn prompt was superseded and then buried in DM scrollback
  When @eli runs the status command
  Then @eli is answered with the table in the board's own words and their hand
  And @eli's pending turn prompt is re-sent carrying live controls
  [test: tests/test_status_command.py::test_the_ack_shows_the_table_in_the_boards_own_words]
  [test: tests/test_status_command.py::test_your_turn_re_sends_your_prompt_with_live_buttons]
  [test: tests/test_status_command.py::test_the_status_roster_is_character_identical_to_the_boards]

Scenario: a code names the game from a direct message that holds none (edge)
  Given @eli reads their prompt in a direct message
  When @eli runs the status command naming the game by its code
  Then the command reaches that game and answers about it
  And the code is resolved to the game's id before anything downstream reads it
  [test: tests/test_status_command.py::test_status_reaches_its_game_by_code_from_a_dm]
  [test: tests/test_game_codes.py::test_a_named_game_is_normalized_to_its_id_before_anything_uses_it]

Scenario: a player in two games can tell which game a message came from
  Given @eli holds a seat in two live games at once
  When each game sends @eli a private message
  Then each message names its own game on its first line
  And a game minted before codes existed names itself by its hex id
  [test: tests/test_game_codes.py::test_every_private_message_names_its_game]
  [test: tests/test_game_codes.py::test_a_private_message_falls_back_to_the_hex_id]

Scenario: a taxation pick refused as stale gets its picker back (edge)
  Given two seats press one taxation window and @ben's press claims a version that is gone
  When the refusal is delivered
  Then @ben is refused and handed a fresh picker in the same delivery
  And nothing is committed
  [test: tests/test_stale_pick_reissue.py::test_a_stale_refused_pick_gets_its_picker_back]
  [test: tests/test_stale_pick_reissue.py::test_the_re_issue_commits_nothing]

Scenario: a status changes nothing and reaches nobody else (edge)
  Given a live game in which @cleo is not the seat on turn
  When @cleo runs the status command
  Then @cleo receives the summary and no prompt at all
  And no version moves and no other seat is prompted
  [test: tests/test_status_command.py::test_an_off_turn_caller_gets_no_prompt_at_all]
  [test: tests/test_status_command.py::test_a_status_commits_nothing]
  [test: tests/test_status_command.py::test_a_status_never_re_prompts_another_seat]

Scenario: a token naming no live game is refused (failure)
  When a player runs the status command naming a token that names no live game
  Then the command is refused naming the token
  And an ended game's code names nothing, having returned to the namespace
  [test: tests/test_status_command.py::test_an_unknown_token_is_refused]
  [test: tests/test_game_codes.py::test_a_dead_games_code_names_nothing]

Scenario: a stranger who knows the code is still denied (failure)
  Given a live game whose code @ana has read
  When @ana, who holds no seat, names that code in a command
  Then the command is denied on the seat check
  And the code has bought its holder nothing a seat does not already give
  [test: tests/test_game_codes.py::test_a_code_is_not_a_capability]
  [test: tests/test_status_command.py::test_a_non_seated_caller_is_denied]

## feat.achievements

Scenario: a first finished game unlocks its badges for their earner
  Given @ana and @ben have never finished a game
  When the turn that completes their game commits
  Then both players' lifetime counters move in the same transaction as the turn
  And the badges each of them crossed come back named, to be told to them alone
  And each earner is sent one private notice naming their badges, with no action
  to press and nothing said in the channel
  And every badge in the catalog reads only counters the fold can write
  And no badge's notice matches any check the live table harness runs
  [test: tests/test_gate_dom_achievements.py::test_a_commit_folds_every_delta_and_returns_only_the_new_claims]
  [test: tests/test_gate_dom_achievements.py::test_every_badge_reads_only_counters_the_fold_can_produce]
  [test: tests/test_achievement_unlocks.py::test_a_new_claim_is_told_to_its_earner_alone]
  [test: tests/test_achievement_unlocks.py::test_the_notice_renders_private_verbatim_and_unpressable]
  [test: tests/test_achievement_unlocks.py::test_no_badge_notice_trips_a_check_the_live_harness_runs]

Scenario: a badge already held is claimed no second time (edge)
  Given @ana already holds the badge for finishing a game
  When a later game of hers completes and clears the same bar again
  Then her counter still moves and the claim comes back with nothing new to tell
  And a redelivery of the turn that first earned it announces nothing at all
  [test: tests/test_gate_dom_achievements.py::test_a_second_qualifying_commit_announces_nothing_again]
  [test: tests/test_achievement_unlocks.py::test_a_redelivered_turn_announces_nothing_again]

Scenario: a player who has never played has a record to read (edge)
  Given @ben has never committed a turn
  When @ben's achievement record is read
  Then it answers with no counters and no claims rather than an error
  And nothing in the whole catalog reads as earned
  And every secret badge carries the hint that is all he can see of it
  And the page he is shown is a real one, naming what to do to open it
  [test: tests/test_gate_dom_achievements.py::test_a_player_with_no_history_has_no_stats_and_no_claims]
  [test: tests/test_gate_dom_achievements.py::test_evaluate_of_a_player_with_no_history_earns_nothing]
  [test: tests/test_gate_dom_achievements.py::test_every_secret_badge_carries_a_hint_and_nothing_else_does]
  [test: tests/test_achievements_browse.py::test_the_zero_state_is_a_real_page]

Scenario: a player browses their badges where there is no game at all
  Given @ben is in a channel that has never held a game
  When @ben asks for his achievements
  Then his own verified request is answered privately, with no game created
  And no game is loaded to answer him and nothing is committed
  And the verb is open to anyone, as every verb answered before a record exists
  must be
  And he is privately shown how many badges he holds and how many each category
  holds, within one message
  And asking for one category names each badge he has earned, states the measure
  still to go on each locked one, and shows a locked secret as a lock and its
  hint alone
  And a category he names in any case, with or without its article, reaches its
  own page, while one nothing recognizes answers with the index
  [test: tests/test_achievements_browse.py::test_the_verb_answers_where_there_is_no_game_to_load]
  [test: tests/test_achievements_browse.py::test_a_signed_slash_command_answers_with_the_page_over_http]
  [test: tests/test_achievements_browse.py::test_every_verb_answered_before_the_load_is_open_to_anyone]
  [test: tests/test_achievements_browse.py::test_a_bare_call_answers_with_the_summary]
  [test: tests/test_achievements_browse.py::test_every_real_page_fits_one_message]
  [test: tests/test_achievements_browse.py::test_an_earned_badge_reads_as_earned_with_its_description]
  [test: tests/test_achievements_browse.py::test_a_locked_visible_badge_reads_as_a_measured_goal]
  [test: tests/test_achievements_browse.py::test_a_locked_secret_reads_as_a_lock_and_its_hint]
  [test: tests/test_achievements_browse.py::test_category_matching_forgives_case_articles_and_punctuation]
  [test: tests/test_achievements_browse.py::test_a_blank_or_unknown_category_answers_with_the_summary]

Scenario: a locked secret's solution reaches nobody who has not earned it
  Given a secret badge @ana has not earned
  When any page of hers is rendered
  Then the badge's own name and description are absent from the row itself
  And absent from every page that row appears on
  And earning it names it in full
  [test: tests/test_gate_dom_achievements.py::test_a_locked_secrets_row_carries_the_hint_and_nothing_else]
  [test: tests/test_achievements_browse.py::test_no_page_prints_a_locked_secrets_name_or_description]
  [test: tests/test_gate_dom_achievements.py::test_an_earned_secret_is_named_in_full]
  [test: tests/test_achievements_browse.py::test_an_earned_secret_is_named_on_its_page]

Scenario: a record that cannot be read is not reported as an empty one (edge)
  Given @ana's workspace has never had a game, or her record cannot be read
  When she asks for her achievements
  Then a workspace with no installation answers with the empty page
  And a read the repository does not carry at all answers with it too, without
  reporting a datastore fault nothing is wrong with
  And a read that failed says so, rather than telling her she holds no badges,
  and is counted as the fault it is
  [test: tests/test_achievements_browse.py::test_a_workspace_with_no_installation_gets_the_zero_state_page]
  [test: tests/test_achievements_browse.py::test_a_repository_missing_either_read_gets_the_zero_state_page]
  [test: tests/test_achievements_browse.py::test_a_read_that_fails_says_so_instead_of_claiming_no_badges]

Scenario: an erased player's career is deleted outright (edge)
  Given @ana holds badges earned in a game she played with @ben
  When @ana is erased
  Then her statistics and her claims are gone from both tables
  And @ben's own record survives intact
  [test: tests/test_gate_dom_achievements.py::test_erasing_a_player_deletes_their_stats_and_claims]
  [test: tests/test_gate_dom_achievements.py::test_deleting_an_installation_cascades_through_both_tables]

Scenario: two turns cross one bar at the same instant (failure)
  Given two of @ana's games commit qualifying turns concurrently
  When both transactions reach the same badge's claim
  Then exactly one of them inserts it and only that one has anything to tell
  And her counters carry both turns
  [test: tests/test_gate_dom_achievements.py::test_two_concurrent_commits_produce_exactly_one_announcer]
  [test: tests/test_gate_dom_achievements.py::test_the_fold_takes_its_row_locks_in_player_order]

Scenario: a fold that fails part-way costs the badges and not the turn (failure)
  Given @ana's counters and claims are already written when the fold fails on @ben
  When the fold unwinds
  Then neither player keeps a row and there is nothing to announce
  And the turn is committed with its receipt, so the move is not refused for a badge
  And a fault from the datastore itself still takes the whole turn back
  [test: tests/test_gate_dom_achievements.py::test_a_fold_fault_costs_every_badge_in_it_and_never_the_turn]
  [test: tests/test_gate_dom_achievements.py::test_a_database_fault_inside_the_fold_still_takes_the_turn_back]
  [test: tests/test_achievement_unlocks.py::test_a_fold_that_raises_leaves_the_turn_committed_and_unannounced]

Scenario: a lost commit never reaches the fold (failure)
  Given @ana's turn is derived from a version the table has moved past
  When the commit is refused
  Then no player row is even locked and her earlier badges stand unchanged
  And a repository that cannot fold at all routes the turn and awards nothing
  [test: tests/test_gate_dom_achievements.py::test_a_lost_commit_never_reaches_the_fold]
  [test: tests/test_achievement_unlocks.py::test_a_repository_without_the_stats_commit_awards_nothing]

## runtime

Scenario: sec.authn - inbound requests are verified before any state access
  [test: tests/test_gate_sec_authn.py::test_tampered_and_stale_requests_rejected]

Scenario: sec.access-control - each command enforces its declared required role
  [test: tests/test_gate_sec_access_control.py::test_authz_matrix]

Scenario: sec.input-validation - malformed payloads are rejected without state change
  [test: tests/test_gate_sec_input_validation.py::test_malformed_input_rejected_without_state_change]

Scenario: sec.errors-logging - security events are logged without hands or secrets
  [test: tests/test_gate_sec_errors_logging.py::test_security_events_are_logged]
  [test: tests/test_gate_sec_errors_logging.py::test_secrets_and_hands_never_appear_in_records]

Scenario: sec.api - only declared routes respond and inbound bursts are shed
  [test: tests/test_gate_sec_api.py::test_only_declared_routes_respond]
  [test: tests/test_gate_sec_api.py::test_burst_beyond_threshold_is_shed]

Scenario: sec.authn - a workspace installs itself and its token is what it posts with
  Given a deployment with a Slack OAuth client pair
  When an admin opens the install route and completes Slack's consent screen
  Then the callback verifies the state belongs to that browser and consumes it once
  And that workspace's bot token is stored on its own installation row
  And a later turn in that workspace is posted with that token, not another's
  [test: tests/test_slack_oauth_install.py::test_a_successful_install_stores_the_nested_team_id_and_never_renders_the_token]
  [test: tests/test_slack_oauth_install.py::test_a_replayed_state_is_refused]
  [test: tests/test_slack_oauth_boundary.py::test_an_installed_token_is_what_a_later_delivery_posts_with]

Scenario: sec.authn - a refused install is refused honestly (edge)
  Given a callback whose state was minted in another browser, or has expired
  When the callback is requested
  Then it is refused and no installation row is written
  And a Slack refusal is reported with Slack's own reason, distinct from an unreachable Slack
  [test: tests/test_slack_oauth_install.py::test_a_state_from_another_browser_cannot_complete_the_install]
  [test: tests/test_slack_oauth_install.py::test_an_unknown_or_expired_state_is_refused_by_the_database_clock]
  [test: tests/test_slack_oauth_install.py::test_the_real_exchange_maps_a_slack_refusal_to_a_400_not_a_502]

Scenario: sec.authn - the install routes are the only ones that authenticate nobody (edge)
  Given the declared route inventory
  When the unauthenticated routes are enumerated
  Then they are exactly health and the two install routes, by name
  [test: tests/test_gate_sec_api.py::test_only_declared_routes_respond]
  [test: tests/test_gate_if_api_contract.py::test_the_declared_route_table_is_exactly_the_seven_served_paths]

Scenario: dom.dalmuti4.notifications - a dead workspace stops being retried
  Given an installation whose token Slack reports as dead
  When the installation is tombstoned
  Then its games resolve to no token and the scheduler stops selecting them
  [test: tests/test_slack_oauth_install.py::test_a_dead_token_tombstones_the_installation_and_stops_its_games]
  [test: tests/test_slack_oauth_store.py::test_a_tombstoned_workspace_is_skipped_by_the_scheduler_scan]

Scenario: rt.config - startup refuses to proceed on a missing or unusable value
  [test: tests/test_gate_rt_config.py::test_missing_or_unusable_value_refuses_start_by_name]

Scenario: rt.backing-services - the datastore is resolved from configuration and injected
  [test: tests/test_gate_rt_backing_services.py::test_repository_contract_holds_across_configured_instances]

Scenario: rt.processes-stateless - a restart between two interactions changes nothing
  [test: tests/test_gate_rt_processes_stateless.py::test_restart_between_interactions_changes_nothing]

Scenario: rt.logs-as-streams - every log line is JSON on stdout
  [test: tests/test_gate_rt_logs_as_streams.py::test_every_log_line_is_json_on_stdout]
  [test: tests/test_gate_rt_logs_as_streams.py::test_the_composition_root_log_writer_emits_json]

Scenario: rt.disposability - SIGTERM stops accepting, drains, and exits zero
  [test: tests/test_gate_rt_disposability.py::test_sigterm_stops_accepting_then_drains_then_exits_zero]

Scenario: rt.dependencies - a clean environment installs and imports from the lock file
  [test: tests/test_gate_rt_dependencies.py::test_clean_environment_install_and_cold_import]

Scenario: rt.build-release-run - the declared entrypoint boots and serves health
  [test: tests/test_gate_rt_build_release_run.py::test_entrypoint_boots_and_serves_health]

Scenario: rt.dev-prod-parity - repository contract tests run on real PostgreSQL
  [test: tests/test_gate_rt_dev_prod_parity.py::test_repository_contract_runs_on_real_postgres]

Scenario: ops.observability - counters advance as a game is driven
  [test: tests/test_gate_ops_observability.py::test_counters_advance_as_a_game_is_driven]

Scenario: ops.reliability-backups - the documented restore procedure is reviewed
  [test: tests/test_gate_ops_reliability_backups.py::test_restore_procedure_is_documented_and_reviewed]

Scenario: ops.cost - the service idles between turns within the cost target
  [test: tests/test_gate_ops_cost.py::test_service_idles_between_turns]

Scenario: ops.deployment - a clean clone builds and boots from committed artifacts
  [test: tests/test_gate_ops_deployment.py::test_clean_clone_builds_and_boots]
