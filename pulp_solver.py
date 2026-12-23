"""
pulp_solver.py - Matematisk PuLP MILP-optimeringsmotor for Fantasy Premier League (FPL)
Løser optimal startellever, kapteinsvalg, prioritert reservebenk og 1-2 overganger med hit-evaluering (-4).
"""
import pulp
import pandas as pd
import numpy as np
import logging

logger = logging.getLogger(__name__)

def _create_binary_var(prob, name: str):
    """Oppretter en binær Lp-variabel kompatibel på tvers av PuLP 2.x, 3.x og 4.x."""
    try:
        if hasattr(prob, "add_variable"):
            return prob.add_variable(name, cat="Binary")
    except Exception:
        pass
    try:
        return pulp.LpVariable(name, cat=pulp.LpBinary)
    except Exception:
        try:
            return pulp.LpVariable(name, cat="Binary")
        except Exception:
            return pulp.LpVariable(name, lowBound=0, upBound=1, cat="Integer")

def _solve_problem(prob):
    """Kjører solver med CBC eller standard tilgjengelig motor uten krasj."""
    try:
        prob.solve(pulp.PULP_CBC_CMD(msg=0))
    except Exception:
        try:
            prob.solve()
        except Exception as e:
            logger.warning(f"PuLP solve-feil: {e}")

def _fallback_starting_xi(squad_players: list[dict], chip_mode: str = None) -> dict:
    """
    Robust heuristisk formasjonsvelger hvis MILP-solveren er utilgjengelig.
    Garanterer gyldig FPL-oppstilling: 1 GK, 3-5 DEF, 2-5 MID, 1-3 FWD (totalt 11 spillere).
    """
    gks = sorted([p for p in squad_players if p.get("position") in ["GKP", "G"]], key=lambda x: float(x.get("ep_next", 0.0)), reverse=True)
    defs = sorted([p for p in squad_players if p.get("position") in ["DEF", "D"]], key=lambda x: float(x.get("ep_next", 0.0)), reverse=True)
    mids = sorted([p for p in squad_players if p.get("position") in ["MID", "M"]], key=lambda x: float(x.get("ep_next", 0.0)), reverse=True)
    fwds = sorted([p for p in squad_players if p.get("position") in ["FWD", "F"]], key=lambda x: float(x.get("ep_next", 0.0)), reverse=True)

    # Minimumskrav
    starters = []
    if gks:
        starters.append(gks[0])
    starters.extend(defs[:3])
    starters.extend(mids[:2])
    starters.extend(fwds[:1])

    # Samle resterende utespillere
    remaining_outfield = defs[3:] + mids[2:] + fwds[1:]
    remaining_outfield_sorted = sorted(remaining_outfield, key=lambda x: float(x.get("ep_next", 0.0)), reverse=True)

    # Fyll opp til 11 spillere med høyest xP innenfor FPL formasjonsregler
    for p in remaining_outfield_sorted:
        if len(starters) == 11:
            break
        pos = p.get("position")
        if pos in ["DEF", "D"] and len([x for x in starters if x.get("position") in ["DEF", "D"]]) < 5:
            starters.append(p)
        elif pos in ["MID", "M"] and len([x for x in starters if x.get("position") in ["MID", "M"]]) < 5:
            starters.append(p)
        elif pos in ["FWD", "F"] and len([x for x in starters if x.get("position") in ["FWD", "F"]]) < 3:
            starters.append(p)

    starter_ids = set(p.get("element_id") or p.get("id") for p in starters)
    bench_raw = [p for p in squad_players if (p.get("element_id") or p.get("id")) not in starter_ids]
    bench_gk = [p for p in bench_raw if p.get("position") in ["GKP", "G"]]
    bench_outfield = sorted([p for p in bench_raw if p.get("position") not in ["GKP", "G"]], key=lambda x: float(x.get("ep_next", 0.0)), reverse=True)
    bench = bench_gk + bench_outfield

    starters_sorted = sorted(starters, key=lambda x: float(x.get("ep_next", 0.0)), reverse=True)
    captain = starters_sorted[0] if starters_sorted else None
    vice_captain = starters_sorted[1] if len(starters_sorted) > 1 else None

    cap_id = captain.get("element_id") or captain.get("id") if captain else None
    vc_id = vice_captain.get("element_id") or vice_captain.get("id") if vice_captain else None

    for p in starters:
        p["is_starter"] = True
        pid = p.get("element_id") or p.get("id")
        p["is_captain"] = (pid == cap_id)
        p["is_vice_captain"] = (pid == vc_id)

    for p in bench:
        p["is_starter"] = False
        p["is_captain"] = False
        p["is_vice_captain"] = False

    n_def = len([p for p in starters if p.get("position") in ["DEF", "D"]])
    n_mid = len([p for p in starters if p.get("position") in ["MID", "M"]])
    n_fwd = len([p for p in starters if p.get("position") in ["FWD", "F"]])
    formation = f"{n_def}-{n_mid}-{n_fwd}"

    sum_starters_xp = sum(float(p.get("ep_next", 0.0)) for p in starters)
    sum_bench_xp = sum(float(p.get("ep_next", 0.0)) for p in bench)
    cap_xp = float(captain.get("ep_next", 0.0)) if captain else 0.0
    cap_bonus = (2.0 * cap_xp) if chip_mode == "3xc" else cap_xp
    bb_bonus = sum_bench_xp if chip_mode == "bboost" else 0.0
    total_xp = round(sum_starters_xp + cap_bonus + bb_bonus, 1)

    return {
        "starters": starters,
        "bench": bench,
        "formation": formation,
        "captain": captain,
        "vice_captain": vice_captain,
        "total_xp": total_xp,
        "raw_starters_xp": round(sum_starters_xp, 1),
        "bench_xp": round(sum_bench_xp, 1),
        "chip_mode": chip_mode
    }

# ---------------------------------------------------------
# 1. Optimal Startellever & Benk (solve_optimal_starting_xi)
# ---------------------------------------------------------
def solve_optimal_starting_xi(squad_players: list[dict], chip_mode: str = None) -> dict:
    """
    Løser Mixed-Integer Linear Programming (MILP) via PuLP for å finne optimal
    startellever (11 spillere) og reservebenk (4 spillere) som maksimerer forventede poeng (xP).
    
    Harde FPL-krav:
    - Nøyaktig 11 spillere i startoppstillingen.
    - Formasjonskrav: Nøyaktig 1 Keeper, 3–5 Forsvar, 2–5 Midtbane, 1–3 Angrep.
    - Kaptein (2x xP) og Visekaptein tildeles automatisk til de to spillerne med høyest xP.
    - Benken rangeres matematisk: Reservekeeper først, deretter utespillere i fallende xP-rekkefølge.
    """
    try:
        prob = pulp.LpProblem("FPL_Optimal_Starting_XI", pulp.LpMaximize)
        
        player_vars = {}
        for i, p in enumerate(squad_players):
            player_vars[i] = _create_binary_var(prob, f"starter_{i}")
        
        # 1. Nøyaktig 11 spillere i startoppstillingen
        prob += pulp.lpSum(player_vars[i] for i in range(len(squad_players))) == 11, "Total_Starters"
        
        # 2. Formasjonskrav
        gk_indices = [i for i, p in enumerate(squad_players) if p.get("position") in ["GKP", "G"]]
        def_indices = [i for i, p in enumerate(squad_players) if p.get("position") in ["DEF", "D"]]
        mid_indices = [i for i, p in enumerate(squad_players) if p.get("position") in ["MID", "M"]]
        fwd_indices = [i for i, p in enumerate(squad_players) if p.get("position") in ["FWD", "F"]]
        
        prob += pulp.lpSum(player_vars[i] for i in gk_indices) == 1, "Exactly_1_GK"
        prob += pulp.lpSum(player_vars[i] for i in def_indices) >= 3, "Min_3_DEF"
        prob += pulp.lpSum(player_vars[i] for i in def_indices) <= 5, "Max_5_DEF"
        prob += pulp.lpSum(player_vars[i] for i in mid_indices) >= 2, "Min_2_MID"
        prob += pulp.lpSum(player_vars[i] for i in mid_indices) <= 5, "Max_5_MID"
        prob += pulp.lpSum(player_vars[i] for i in fwd_indices) >= 1, "Min_1_FWD"
        prob += pulp.lpSum(player_vars[i] for i in fwd_indices) <= 3, "Max_3_FWD"
        
        # 3. Objektiv: Maksimer sum xP
        prob += pulp.lpSum(player_vars[i] * float(squad_players[i].get("ep_next", 0.0)) for i in range(len(squad_players))), "Maximize_xP"
        
        _solve_problem(prob)
        
        starter_indices = [i for i in range(len(squad_players)) if player_vars[i].varValue and player_vars[i].varValue > 0.5]
        if len(starter_indices) != 11:
            return _fallback_starting_xi(squad_players, chip_mode=chip_mode)

        bench_indices = [i for i in range(len(squad_players)) if i not in starter_indices]
        
        starters = [dict(squad_players[i]) for i in starter_indices]
        bench_raw = [dict(squad_players[i]) for i in bench_indices]
        
        # Sorter benk: Reservekeeper først, deretter utespillere i fallende xP-rekkefølge
        bench_gk = [p for p in bench_raw if p.get("position") in ["GKP", "G"]]
        bench_outfield = sorted([p for p in bench_raw if p.get("position") not in ["GKP", "G"]], 
                                key=lambda x: float(x.get("ep_next", 0.0)), reverse=True)
        bench = bench_gk + bench_outfield
        
        # Kaptein og Visekaptein
        starters_sorted_by_xp = sorted(starters, key=lambda x: float(x.get("ep_next", 0.0)), reverse=True)
        captain = starters_sorted_by_xp[0] if starters_sorted_by_xp else None
        vice_captain = starters_sorted_by_xp[1] if len(starters_sorted_by_xp) > 1 else None
        
        cap_id = captain.get("element_id") or captain.get("id") if captain else None
        vc_id = vice_captain.get("element_id") or vice_captain.get("id") if vice_captain else None
        
        for p in starters:
            p["is_starter"] = True
            pid = p.get("element_id") or p.get("id")
            p["is_captain"] = (pid == cap_id)
            p["is_vice_captain"] = (pid == vc_id)
            
        for p in bench:
            p["is_starter"] = False
            p["is_captain"] = False
            p["is_vice_captain"] = False
            
        n_def = len([p for p in starters if p.get("position") in ["DEF", "D"]])
        n_mid = len([p for p in starters if p.get("position") in ["MID", "M"]])
        n_fwd = len([p for p in starters if p.get("position") in ["FWD", "F"]])
        formation = f"{n_def}-{n_mid}-{n_fwd}"
        
        sum_starters_xp = sum(float(p.get("ep_next", 0.0)) for p in starters)
        sum_bench_xp = sum(float(p.get("ep_next", 0.0)) for p in bench)
        cap_xp = float(captain.get("ep_next", 0.0)) if captain else 0.0
        cap_bonus = (2.0 * cap_xp) if chip_mode == "3xc" else cap_xp
        bb_bonus = sum_bench_xp if chip_mode == "bboost" else 0.0
        total_xp = round(sum_starters_xp + cap_bonus + bb_bonus, 1)
        
        return {
            "starters": starters,
            "bench": bench,
            "formation": formation,
            "captain": captain,
            "vice_captain": vice_captain,
            "total_xp": total_xp,
            "raw_starters_xp": round(sum_starters_xp, 1),
            "bench_xp": round(sum_bench_xp, 1),
            "chip_mode": chip_mode
        }
    except Exception as e:
        logger.warning(f"Feil i solve_optimal_starting_xi, bruker fallback: {e}")
        return _fallback_starting_xi(squad_players, chip_mode=chip_mode)

# ---------------------------------------------------------
# 2. Transfer Optimizer & Hit-Evaluator (solve_transfers_pulp)
# ---------------------------------------------------------
def solve_transfers_pulp(
    squad_players: list[dict],
    bank: float,
    all_players_df: pd.DataFrame,
    max_transfers: int = 1,
    horizon: int = 3,
    allow_hits: bool = False
) -> dict:
    """
    Løser optimal 1-overgang (gratisbytte) og 2-overganger (-4 hit) via PuLP MILP over en rullerende horisont.
    
    - Respekterer budsjett: Salgssum + bank >= Kjøpesum.
    - Respekterer kvoter: Maks 3 spillere per Premier League-klubb.
    - Hit-evaluator: Flagger '🟢 ANBEFALT HIT' hvis netto forventet gevinst over horisonten overstiger 4 poeng.
    """
    xp_col = f"xp_{horizon}gw" if f"xp_{horizon}gw" in all_players_df.columns else "ep_next"
    
    squad_ids = set(p.get("element_id") or p.get("id") for p in squad_players)
    selling_budget = sum(float(p.get("cost", 5.0)) for p in squad_players) + bank
    
    baseline_opt = solve_optimal_starting_xi(squad_players)
    baseline_xp = baseline_opt["total_xp"]
    
    # Begrens kandidatpoolen til relevante spillere for lynrask løsning (< 2 sekunder)
    top_candidates_per_pos = []
    for pos in ["GKP", "DEF", "MID", "FWD"]:
        sub = all_players_df[
            (all_players_df["position"] == pos) & 
            (all_players_df["status"] == "a")
        ].sort_values(by=xp_col, ascending=False).head(20)
        top_candidates_per_pos.append(sub)
    
    pool_df = pd.concat(top_candidates_per_pos).drop_duplicates(subset=["id"]).reset_index(drop=True)
    current_in_db = all_players_df[all_players_df["id"].isin(squad_ids)]
    pool_df = pd.concat([pool_df, current_in_db]).drop_duplicates(subset=["id"]).reset_index(drop=True)
    
    eval_transfers = [1]
    if allow_hits or max_transfers >= 2:
        eval_transfers.append(2)
        
    best_overall_transfer = None
    best_overall_net_gain = -999.0
    all_evaluated = []
    
    for T in eval_transfers:
        try:
            prob = pulp.LpProblem(f"FPL_Transfers_T{T}", pulp.LpMaximize)
            n = len(pool_df)
            x = {i: _create_binary_var(prob, f"x_{i}") for i in range(n)}
            
            # 1. Nøyaktig 15 spillere
            prob += pulp.lpSum(x[i] for i in range(n)) == 15, "Total_Squad_15"
            
            # 2. Posisjoner: 2 GKP, 5 DEF, 5 MID, 3 FWD
            prob += pulp.lpSum(x[i] for i in range(n) if pool_df.iloc[i]["position"] == "GKP") == 2, "2_GKP"
            prob += pulp.lpSum(x[i] for i in range(n) if pool_df.iloc[i]["position"] == "DEF") == 5, "5_DEF"
            prob += pulp.lpSum(x[i] for i in range(n) if pool_df.iloc[i]["position"] == "MID") == 5, "5_MID"
            prob += pulp.lpSum(x[i] for i in range(n) if pool_df.iloc[i]["position"] == "FWD") == 3, "3_FWD"
            
            # 3. Budsjett
            prob += pulp.lpSum(x[i] * float(pool_df.iloc[i]["cost"]) for i in range(n)) <= selling_budget + 0.01, "Budget"
            
            # 4. Klubbkvote (maks 3 spillere per lag)
            for team_name in pool_df["team"].unique():
                prob += pulp.lpSum(x[i] for i in range(n) if pool_df.iloc[i]["team"] == team_name) <= 3, f"Club_Quota_{team_name}"
                
            # 5. Antall overganger = T (nøyaktig 15 - T beholdes)
            retained_indices = [i for i in range(n) if pool_df.iloc[i]["id"] in squad_ids]
            prob += pulp.lpSum(x[i] for i in retained_indices) == 15 - T, f"Exact_{T}_Transfers"
            
            # 6. Objektiv: Maksimer sum horisont-xP
            prob += pulp.lpSum(x[i] * float(pool_df.iloc[i][xp_col]) for i in range(n)), "Objective_xP"
            
            _solve_problem(prob)
            
            chosen_indices = [i for i in range(n) if x[i].varValue and x[i].varValue > 0.5]
            if len(chosen_indices) == 15:
                chosen_players = pool_df.iloc[chosen_indices].to_dict(orient="records")
                
                chosen_ids = set(p["id"] for p in chosen_players)
                transfers_out = [p for p in squad_players if (p.get("element_id") or p.get("id")) not in chosen_ids]
                transfers_in = [p for p in chosen_players if p["id"] not in squad_ids]
                
                squad_formatted = []
                for p in chosen_players:
                    squad_formatted.append({
                        "element_id": p["id"],
                        "id": p["id"],
                        "name": p["name"],
                        "full_name": p.get("full_name", p["name"]),
                        "position": p["position"],
                        "team": p["team"],
                        "team_short": p["team"],
                        "cost": p["cost"],
                        "ep_next": p.get("ep_next", 0.0),
                        "xp_3gw": p.get("xp_3gw", 0.0),
                        "fixture": p.get("next_fixture", ""),
                        "is_blank": p.get("is_blank_next", False),
                        "is_double": p.get("is_double_next", False),
                        "chance_of_playing": p.get("chance_of_playing", 100),
                        "status": p.get("status", "a"),
                        "photo_url": p.get("photo_url", ""),
                        "badge_url": p.get("badge_url", ""),
                        "club_gradient": p.get("club_gradient", "")
                    })
                    
                new_opt = solve_optimal_starting_xi(squad_formatted)
                new_xp_next = new_opt["total_xp"]
                
                hit_penalty = 4 if T == 2 else 0
                gross_gain = round(new_xp_next - baseline_xp, 1)
                net_gain = round(gross_gain - hit_penalty, 1)
                
                squad_xp_map = {row["id"]: float(row.get(xp_col, row.get("ep_next", 0.0))) for _, row in all_players_df.iterrows()}
                new_horizon_xp = sum(float(p.get(xp_col, squad_xp_map.get(p.get("id"), 0.0))) for p in chosen_players)
                old_horizon_xp = sum(float(p.get(xp_col, squad_xp_map.get(p.get("element_id") or p.get("id"), p.get("ep_next", 0.0)))) for p in squad_players)
                horizon_gross_gain = round(new_horizon_xp - old_horizon_xp, 1)
                horizon_net_gain = round(horizon_gross_gain - hit_penalty, 1)
                
                hit_recommended = (T == 2) and (horizon_net_gain >= 4.0 or net_gain >= 1.0)
                
                plan_entry = {
                    "num_transfers": T,
                    "transfers_out": transfers_out,
                    "transfers_in": transfers_in,
                    "hit_penalty": hit_penalty,
                    "gross_gain": gross_gain,
                    "net_gain": net_gain,
                    "horizon_gross_gain": horizon_gross_gain,
                    "horizon_net_gain": horizon_net_gain,
                    "hit_recommended": hit_recommended,
                    "new_squad": squad_formatted,
                    "new_optimal_xi": new_opt,
                    "remaining_bank": round(selling_budget - sum(p["cost"] for p in chosen_players), 1)
                }
                all_evaluated.append(plan_entry)
                
                if net_gain > best_overall_net_gain:
                    best_overall_net_gain = net_gain
                    best_overall_transfer = plan_entry
        except Exception as e:
            logger.warning(f"Feil ved evaluering av overganger T={T}: {e}")
                
    sell_candidates = sorted(squad_players, key=lambda p: (float(p.get("ep_next", 0.0)) / max(0.1, float(p.get("cost", 5.0)))), reverse=False)[:5]
    buy_candidates = all_players_df[
        (~all_players_df["id"].isin(squad_ids)) &
        (all_players_df["status"] == "a")
    ].sort_values(by=xp_col, ascending=False).head(5).to_dict(orient="records")
    
    return {
        "best_plan": best_overall_transfer,
        "all_plans": all_evaluated,
        "baseline_xp": baseline_xp,
        "top_sells": sell_candidates,
        "top_buys": buy_candidates
    }


# ---------------------------------------------------------
# 3. Full 15-manns Wildcard & Free Hit MILP Solver
# ---------------------------------------------------------
def _format_squad_records(chosen_players: list[dict]) -> list[dict]:
    """Konverterer spillerrader fra all_players_df til komplett FUT-kort-kompatibel tropp."""
    squad_formatted = []
    for p in chosen_players:
        squad_formatted.append({
            "element_id": p["id"],
            "id": p["id"],
            "name": p["name"],
            "full_name": p.get("full_name", p["name"]),
            "position": p["position"],
            "team": p["team"],
            "team_short": p.get("team_short", p["team"]),
            "team_name": p.get("team_name", p["team"]),
            "team_id": p.get("team_id", 1),
            "team_code": p.get("team_code", 1),
            "cost": float(p["cost"]),
            "form": float(p.get("form", 0.0)),
            "ep_next": float(p.get("ep_next", 0.0)),
            "xp_3gw": float(p.get("xp_3gw", 0.0)),
            "xp_5gw": float(p.get("xp_5gw", p.get("xp_3gw", 0.0))),
            "fixture": p.get("next_fixture", ""),
            "is_blank": bool(p.get("is_blank_next", False)),
            "is_double": bool(p.get("is_double_next", False)),
            "chance_of_playing": p.get("chance_of_playing", 100),
            "status": p.get("status", "a"),
            "photo_url": p.get("photo_url", ""),
            "legacy_photo_url": p.get("legacy_photo_url", ""),
            "badge_url": p.get("badge_url", ""),
            "club_gradient": p.get("club_gradient", ""),
        })
    return squad_formatted


def _solve_full_squad_milp(
    squad_players: list[dict],
    bank: float,
    all_players_df: pd.DataFrame,
    xp_col: str,
    bench_weight: float = 0.15,
    mode_name: str = "Wildcard"
) -> dict:
    """
    Bygger en komplett 15-manns FPL-tropp fra bunnen av (Wildcard eller Free Hit)
    innenfor eksakt budsjett (nåværende troppsverdi + bank), med 11 optimalt valgte
    startere + 1 kaptein (2x) + 4 benkespillere.
    """
    squad_ids = set(p.get("element_id") or p.get("id") for p in squad_players)
    selling_budget = round(sum(float(p.get("cost", 5.0)) for p in squad_players) + float(bank), 1)

    # Kandidatpool: Kun aktive spillere med reell spilletid + rimelige benkefyllere + nåværende tropp
    max_mins_seen = float(all_players_df["minutes"].max()) if "minutes" in all_players_df.columns and not all_players_df.empty else 0.0
    min_active_mins = max(90.0, max_mins_seen * 0.25)

    pool_parts = []
    for pos in ["GKP", "DEF", "MID", "FWD"]:
        pos_df = all_players_df[(all_players_df["position"] == pos) & (all_players_df["status"] == "a")]
        active_pos_df = pos_df[(pos_df["minutes"] >= min_active_mins) & (pos_df["form"] > 0)] if "minutes" in pos_df.columns else pos_df
        if len(active_pos_df) < 10:
            active_pos_df = pos_df
        top_xp = active_pos_df.sort_values(by=xp_col, ascending=False).head(25)
        # Inkluder billige spillende enablers for budsjettfleksibilitet
        cheap_playing = active_pos_df.sort_values(by=["cost", xp_col], ascending=[True, False]).head(10)
        cheapest_any = pos_df.sort_values(by=["cost", xp_col], ascending=[True, False]).head(6)
        pool_parts.extend([top_xp, cheap_playing, cheapest_any])

    current_in_db = all_players_df[all_players_df["id"].isin(squad_ids)]
    pool_parts.append(current_in_db)
    pool_df = pd.concat(pool_parts).drop_duplicates(subset=["id"]).reset_index(drop=True)

    n = len(pool_df)
    prob = pulp.LpProblem(f"FPL_Full_{mode_name}", pulp.LpMaximize)

    in_sq = {i: _create_binary_var(prob, f"sq_{i}") for i in range(n)}
    start = {i: _create_binary_var(prob, f"st_{i}") for i in range(n)}
    cap = {i: _create_binary_var(prob, f"cp_{i}") for i in range(n)}

    # 1. Tropp: 15 spillere (2 GKP, 5 DEF, 5 MID, 3 FWD)
    prob += pulp.lpSum(in_sq[i] for i in range(n)) == 15, "Squad_15"
    prob += pulp.lpSum(in_sq[i] for i in range(n) if pool_df.iloc[i]["position"] == "GKP") == 2, "Squad_2_GKP"
    prob += pulp.lpSum(in_sq[i] for i in range(n) if pool_df.iloc[i]["position"] == "DEF") == 5, "Squad_5_DEF"
    prob += pulp.lpSum(in_sq[i] for i in range(n) if pool_df.iloc[i]["position"] == "MID") == 5, "Squad_5_MID"
    prob += pulp.lpSum(in_sq[i] for i in range(n) if pool_df.iloc[i]["position"] == "FWD") == 3, "Squad_3_FWD"

    # 2. Budsjett & Klubbkvote (maks 3 per klubb)
    prob += pulp.lpSum(in_sq[i] * float(pool_df.iloc[i]["cost"]) for i in range(n)) <= selling_budget + 0.01, "Budget"
    for team_name in pool_df["team"].unique():
        prob += pulp.lpSum(in_sq[i] for i in range(n) if pool_df.iloc[i]["team"] == team_name) <= 3, f"Club_{team_name}"

    # 3. Startellever: 11 spillere (må være i troppen)
    prob += pulp.lpSum(start[i] for i in range(n)) == 11, "Start_11"
    prob += pulp.lpSum(start[i] for i in range(n) if pool_df.iloc[i]["position"] == "GKP") == 1, "Start_1_GKP"
    prob += pulp.lpSum(start[i] for i in range(n) if pool_df.iloc[i]["position"] == "DEF") >= 3, "Start_Min3_DEF"
    prob += pulp.lpSum(start[i] for i in range(n) if pool_df.iloc[i]["position"] == "DEF") <= 5, "Start_Max5_DEF"
    prob += pulp.lpSum(start[i] for i in range(n) if pool_df.iloc[i]["position"] == "MID") >= 2, "Start_Min2_MID"
    prob += pulp.lpSum(start[i] for i in range(n) if pool_df.iloc[i]["position"] == "MID") <= 5, "Start_Max5_MID"
    prob += pulp.lpSum(start[i] for i in range(n) if pool_df.iloc[i]["position"] == "FWD") >= 1, "Start_Min1_FWD"
    prob += pulp.lpSum(start[i] for i in range(n) if pool_df.iloc[i]["position"] == "FWD") <= 3, "Start_Max3_FWD"

    # 4. Kaptein: nøyaktig 1 blant starterne
    prob += pulp.lpSum(cap[i] for i in range(n)) == 1, "One_Captain"
    for i in range(n):
        prob += start[i] <= in_sq[i], f"Start_InSq_{i}"
        prob += cap[i] <= start[i], f"Cap_InStart_{i}"

    # 5. Objektiv: Startere (1.0) + Kaptein-ekstra (1.0) + Benk (bench_weight)
    # Merk: bench_i = in_sq[i] - start[i] -> vektet sum = (1 - bw)*start + bw*in_sq + cap
    obj_terms = []
    for i in range(n):
        val = float(pool_df.iloc[i][xp_col])
        obj_terms.append((1.0 - bench_weight) * val * start[i] + bench_weight * val * in_sq[i] + val * cap[i])
    prob += pulp.lpSum(obj_terms), "Maximize_Full_Squad_xP"

    _solve_problem(prob)

    chosen_indices = [i for i in range(n) if in_sq[i].varValue and in_sq[i].varValue > 0.5]
    if len(chosen_indices) != 15:
        return {"success": False, "error": f"Kunne ikke finne gyldig 15-manns {mode_name}-tropp innen budsjettet (£{selling_budget:.1f}m)."}

    # Normaliser ep_next på nåværende tropp fra all_players_df for epler-mot-epler-sammenligning
    ep_next_map = {int(row["id"]): float(row.get("ep_next", 0.0)) for _, row in all_players_df.iterrows()}
    cur_squad_norm = []
    for p in squad_players:
        p_copy = dict(p)
        pid = int(p_copy.get("element_id") or p_copy.get("id"))
        if pid in ep_next_map:
            p_copy["ep_next"] = ep_next_map[pid]
        cur_squad_norm.append(p_copy)

    chosen_players = pool_df.iloc[chosen_indices].to_dict(orient="records")
    new_squad = _format_squad_records(chosen_players)
    new_opt = solve_optimal_starting_xi(new_squad)
    cur_opt = solve_optimal_starting_xi(cur_squad_norm)

    chosen_ids = set(p["id"] for p in chosen_players)
    players_kept = [p for p in cur_squad_norm if (p.get("element_id") or p.get("id")) in chosen_ids]
    players_out = [p for p in cur_squad_norm if (p.get("element_id") or p.get("id")) not in chosen_ids]
    players_in = [p for p in new_squad if p["id"] not in squad_ids]

    xp_map = {int(row["id"]): float(row.get(xp_col, row.get("ep_next", 0.0))) for _, row in all_players_df.iterrows()}

    # Beregn sammenligning over horisont (Start 11 + Kaptein for både nåværende og ny tropp)
    cur_starters_hor = sum(xp_map.get(int(p.get("element_id") or p.get("id")), float(p.get("ep_next", 0.0))) for p in cur_opt["starters"])
    cur_cap_hor = xp_map.get(int(cur_opt["captain"].get("element_id") or cur_opt["captain"].get("id")), 0.0) if cur_opt["captain"] else 0.0
    cur_bench_hor = sum(xp_map.get(int(p.get("element_id") or p.get("id")), float(p.get("ep_next", 0.0))) for p in cur_opt["bench"])

    new_starters_hor = sum(xp_map.get(int(p["id"]), float(p.get("ep_next", 0.0))) for p in new_opt["starters"])
    new_cap_hor = xp_map.get(int(new_opt["captain"]["id"]), 0.0) if new_opt["captain"] else 0.0
    new_bench_hor = sum(xp_map.get(int(p["id"]), float(p.get("ep_next", 0.0))) for p in new_opt["bench"])

    # Når BB planlegges: benken teller fullt i 1 av rundene (tilsvarer ~1/horizon av horisont-xP)
    bb_bench_share = 0.25 if bench_weight >= 0.30 else 0.0
    cur_total_hor = round(cur_starters_hor + cur_cap_hor + cur_bench_hor * bb_bench_share, 1)
    new_total_hor = round(new_starters_hor + new_cap_hor + new_bench_hor * bb_bench_share, 1)
    horizon_gain = round(new_total_hor - cur_total_hor, 1)

    next_gw_gain = round(new_opt["total_xp"] - cur_opt["total_xp"], 1)
    remaining_bank = round(selling_budget - sum(p["cost"] for p in new_squad), 1)

    return {
        "success": True,
        "mode": mode_name,
        "xp_col": xp_col,
        "budget_total": selling_budget,
        "remaining_bank": remaining_bank,
        "new_squad": new_squad,
        "optimal_xi": new_opt,
        "current_xi": cur_opt,
        "players_kept": players_kept,
        "players_out": players_out,
        "players_in": players_in,
        "num_changes": len(players_in),
        "current_next_xp": cur_opt["total_xp"],
        "new_next_xp": new_opt["total_xp"],
        "next_gw_gain": next_gw_gain,
        "current_horizon_xp": cur_total_hor,
        "new_horizon_xp": new_total_hor,
        "horizon_gain": horizon_gain,
        "new_bench_xp": new_opt.get("bench_xp", 0.0),
    }


def solve_wildcard_squad(
    squad_players: list[dict],
    bank: float,
    all_players_df: pd.DataFrame,
    horizon: int = 5,
    optimize_for_bb: bool = False
) -> dict:
    """Bygger optimal 15-manns Wildcard-tropp over valgt horisont (3–5 runder)."""
    xp_col = f"xp_{horizon}gw" if f"xp_{horizon}gw" in all_players_df.columns else ("xp_5gw" if "xp_5gw" in all_players_df.columns else "ep_next")
    bw = 0.35 if optimize_for_bb else 0.14
    return _solve_full_squad_milp(
        squad_players=squad_players,
        bank=bank,
        all_players_df=all_players_df,
        xp_col=xp_col,
        bench_weight=bw,
        mode_name="Wildcard_BB" if optimize_for_bb else "Wildcard"
    )


def solve_free_hit_squad(
    squad_players: list[dict],
    bank: float,
    all_players_df: pd.DataFrame
) -> dict:
    """Bygger optimalt 1-rundes Free Hit-lag (maksimaliserer Start 11 + Kaptein for neste GW)."""
    return _solve_full_squad_milp(
        squad_players=squad_players,
        bank=bank,
        all_players_df=all_players_df,
        xp_col="ep_next",
        bench_weight=0.01,
        mode_name="FreeHit"
    )


# ---------------------------------------------------------
# 4. Smart Chip-Strategirådgiver (Wildcard, FH, BB, TC)
# ---------------------------------------------------------
def analyze_chip_strategy(
    squad_players: list[dict],
    bank: float,
    all_players_df: pd.DataFrame,
    chip_status: dict,
    chip_projections: dict,
    active_available_overrides: dict = None,
    horizon: int = 5
) -> dict:
    """
    Analyserer alle gjenværende chips (Wildcard, Free Hit, Bench Boost, Triple Captain)
    over kommende runder, tar hensyn til utløpsdatoer (f.eks. GW 19 / 1. januar) og
    1-chip-per-runde-regelen, og lager en optimal GW-for-GW handlingsplan.
    """
    from itertools import permutations

    gws = chip_projections.get("gws", [])
    gw_meta = chip_projections.get("gw_meta", {})
    p_gw_xp = chip_projections.get("player_gw_xp", {})
    p_gw_fdr = chip_projections.get("player_gw_fdr", {})
    p_gw_blank = chip_projections.get("player_gw_blank", {})
    p_gw_double = chip_projections.get("player_gw_double", {})

    next_gw = chip_status.get("next_gw", gws[0] if gws else 1)
    chips_info = chip_status.get("chips", {})

    # Respekter brukerens manuelle chip-valg (hvis angitt)
    avail_map = {}
    for k in ["wildcard", "freehit", "bboost", "3xc"]:
        if active_available_overrides and k in active_available_overrides:
            avail_map[k] = bool(active_available_overrides[k])
        else:
            avail_map[k] = bool(chips_info.get(k, {}).get("available", False))

    # 1. Evaluer nåværende tropp for hver kommende GW
    gw_evals = []
    for gw in gws:
        sim_squad = []
        for p in squad_players:
            pid = int(p.get("element_id") or p.get("id"))
            xp_val = float(p_gw_xp.get(pid, {}).get(gw, p.get("ep_next", 0.0)))
            fdr_val = float(p_gw_fdr.get(pid, {}).get(gw, 3.0))
            is_bgw = bool(p_gw_blank.get(pid, {}).get(gw, False))
            is_dgw = bool(p_gw_double.get(pid, {}).get(gw, False))
            sim_p = dict(p)
            sim_p["ep_next"] = xp_val
            sim_p["gw_fdr"] = fdr_val
            sim_p["gw_blank"] = is_bgw
            sim_p["gw_double"] = is_dgw
            sim_squad.append(sim_p)

        opt = solve_optimal_starting_xi(sim_squad)
        starters = opt["starters"]
        bench = opt["bench"]
        cap = opt["captain"]

        xi_xp = float(opt["total_xp"])
        bench_xp = float(opt.get("bench_xp", sum(float(b.get("ep_next", 0.0)) for b in bench)))
        bench_playing = sum(1 for b in bench if float(b.get("ep_next", 0.0)) >= 1.5)
        cap_xp = float(cap.get("ep_next", 0.0)) if cap else 0.0
        cap_name = cap["name"] if cap else "-"
        cap_is_dgw = bool(cap.get("gw_double", False)) if cap else False

        avg_fdr = round(sum(float(s.get("gw_fdr", 3.0)) for s in starters) / max(1, len(starters)), 2)
        blank_cnt = sum(1 for s in starters if s.get("gw_blank"))
        double_cnt = sum(1 for s in sim_squad if s.get("gw_double"))

        meta = gw_meta.get(gw, {})
        gw_evals.append({
            "gw": gw,
            "deadline_short": meta.get("deadline_short", ""),
            "xi_xp": round(xi_xp, 1),
            "bench_xp": round(bench_xp, 1),
            "bench_playing": bench_playing,
            "captain_name": cap_name,
            "captain_xp": round(cap_xp, 1),
            "captain_dgw": cap_is_dgw,
            "avg_fdr": avg_fdr,
            "blank_starters": blank_cnt,
            "double_players": double_cnt,
            "dgw_teams": meta.get("dgw_teams", []),
            "bgw_teams": meta.get("bgw_teams", []),
        })

    # 2. Kjør faktiske PuLP-simuleringer for Wildcard & Free Hit for neste runde
    wc_res = solve_wildcard_squad(squad_players, bank, all_players_df, horizon=min(5, max(3, horizon)), optimize_for_bb=avail_map.get("bboost", False)) if avail_map.get("wildcard") else None
    fh_res = solve_free_hit_squad(squad_players, bank, all_players_df) if avail_map.get("freehit") else None

    wc_hor_gain = float(wc_res["horizon_gain"]) if (wc_res and wc_res.get("success")) else 0.0
    wc_next_gain = float(wc_res["next_gw_gain"]) if (wc_res and wc_res.get("success")) else 0.0
    fh_next_gain = float(fh_res["next_gw_gain"]) if (fh_res and fh_res.get("success")) else 0.0

    # Beregn estimert verdi for hver chip i hver GW (for å finne beste GW uten kollisjon)
    avg_xi = (sum(r["xi_xp"] for r in gw_evals) / len(gw_evals)) if gw_evals else 50.0
    chip_gw_scores = {c: {} for c in ["wildcard", "freehit", "bboost", "3xc"]}
    chip_gw_reasons = {c: {} for c in ["wildcard", "freehit", "bboost", "3xc"]}

    for idx, r in enumerate(gw_evals):
        gw = r["gw"]
        # Bench Boost: direkte benke-xP + bonus for 4 spillende + DGW
        bb_val = r["bench_xp"] + (1.5 if r["bench_playing"] == 4 else (-2.0 if r["bench_playing"] <= 2 else 0.0)) + (1.0 * r["double_players"])
        chip_gw_scores["bboost"][gw] = round(bb_val, 1)
        chip_gw_reasons["bboost"][gw] = f"Benk: {r['bench_xp']:.1f} xP ({r['bench_playing']}/4 spillende)"

        # Triple Captain: kapteinens ekstra xP + DGW-bonus
        tc_val = r["captain_xp"] + (3.0 if r["captain_dgw"] else 0.0)
        chip_gw_scores["3xc"][gw] = round(tc_val, 1)
        chip_gw_reasons["3xc"][gw] = f"{r['captain_name']} ({r['captain_xp']:.1f} xP{' • DGW!' if r['captain_dgw'] else ''})"

        # Free Hit: best når nåværende lag har lavest xP / tøffest FDR / BGW
        if idx == 0 and fh_res and fh_res.get("success"):
            fh_val = max(2.0, fh_next_gain)
            fh_reason = f"+{fh_next_gain:.1f} xP vs. ditt lag (Snitt FDR {r['avg_fdr']:.2f})"
        else:
            weakness = max(0.0, avg_xi - r["xi_xp"])
            fdr_pen = max(0.0, (r["avg_fdr"] - 2.8) * 6.0)
            bgw_bonus = r["blank_starters"] * 5.0
            dgw_bonus = 4.0 if r["dgw_teams"] else 0.0
            fh_val = round(6.0 + weakness + fdr_pen + bgw_bonus + dgw_bonus, 1)
            fh_reason = f"Laget ditt har {r['xi_xp']:.1f} xP (Snitt FDR {r['avg_fdr']:.2f})"
            if r["blank_starters"] > 0:
                fh_reason += f" • {r['blank_starters']} BGW!"
        chip_gw_scores["freehit"][gw] = round(fh_val, 1)
        chip_gw_reasons["freehit"][gw] = fh_reason

        # Wildcard: mer verdi jo tidligere i horisonten hvis laget trenger ombygging (mer tid å høste gevinst)
        wc_base = max(4.0, wc_hor_gain if wc_hor_gain > 0 else 8.0)
        # Lett fortrinn for tidlig bruk (flere runder med bedre lag) + når laget har svak runde
        decay_bonus = max(0.0, (len(gw_evals) - idx - 1) * 1.2)
        wc_val = round(wc_base + decay_bonus + max(0.0, (avg_xi - r["xi_xp"]) * 0.4), 1)
        chip_gw_scores["wildcard"][gw] = wc_val
        chip_gw_reasons["wildcard"][gw] = f"+{wc_hor_gain:.1f} xP over {min(5, max(3, horizon))} GW ({wc_res['num_changes']} endringer)" if (wc_res and wc_res.get("success")) else "Full tropp-ombygging"

    # 3. Finn optimal ikke-overlappende plan for alle tilgjengelige chips som utløper snart (f.eks. før GW 19)
    expiring_avail = []
    other_avail = []
    for k in ["wildcard", "freehit", "bboost", "3xc"]:
        if not avail_map.get(k):
            continue
        info = chips_info.get(k, {})
        stop_ev = int(info.get("stop_event", 38))
        gws_left = max(0, stop_ev - next_gw + 1)
        if stop_ev < 38 and gws_left <= 6:
            expiring_avail.append((k, stop_ev))
        else:
            other_avail.append((k, stop_ev))

    recommended_schedule = []
    assigned_gws = {}

    if expiring_avail:
        # Maks stop_event blant utløpende (typisk GW 19)
        window_gws = [r["gw"] for r in gw_evals if r["gw"] <= max(s for _, s in expiring_avail)]
        chips_to_place = [k for k, _ in expiring_avail]

        if len(window_gws) >= len(chips_to_place) and len(chips_to_place) <= 4:
            best_total = -1e9
            best_assign = None
            for perm_gws in permutations(window_gws, len(chips_to_place)):
                mapping = dict(zip(chips_to_place, perm_gws))
                # Sjekk at hver chip er innenfor sin stop_event
                valid = True
                for ck, stop_ev in expiring_avail:
                    if mapping[ck] > stop_ev:
                        valid = False
                        break
                if not valid:
                    continue

                score = sum(chip_gw_scores[ck].get(mapping[ck], 0.0) for ck in chips_to_place)
                # Strategisk synergi: Wildcard FØR Bench Boost er gull verdt!
                if "wildcard" in mapping and "bboost" in mapping:
                    if mapping["wildcard"] < mapping["bboost"]:
                        score += 5.5  # WC setter opp perfekt 15-manns BB-tropp!
                    else:
                        score -= 2.0
                # Ikke bruk Free Hit rett etter Wildcard (bortkastet WC-effekt den runden)
                if "wildcard" in mapping and "freehit" in mapping:
                    if mapping["freehit"] == mapping["wildcard"] + 1:
                        score -= 3.5

                if score > best_total:
                    best_total = score
                    best_assign = mapping

            if best_assign:
                assigned_gws.update(best_assign)
        else:
            # Færre runder igjen enn chips (kritisk!): prioriter de mest verdifulle chipsene
            ranked_chips = sorted(chips_to_place, key=lambda ck: max(chip_gw_scores[ck].get(g, 0) for g in window_gws), reverse=True)
            for ck, gw in zip(ranked_chips, window_gws):
                assigned_gws[ck] = gw

    # For ikke-utløpende chips: velg beste GW i horisonten som ikke allerede er tatt
    for ck, stop_ev in other_avail:
        free_gws = [r["gw"] for r in gw_evals if r["gw"] <= stop_ev and r["gw"] not in assigned_gws.values()]
        if free_gws:
            best_g = max(free_gws, key=lambda g: chip_gw_scores[ck].get(g, 0.0))
            assigned_gws[ck] = best_g

    # Bygg anbefalt tidsplan sortert etter GW
    meta_labels = {
        "wildcard": ("🃏", "Wildcard"),
        "freehit": ("⚡", "Free Hit"),
        "bboost": ("🪑", "Bench Boost"),
        "3xc": ("👑", "Triple Captain")
    }
    gw_to_chip = {gw: ck for ck, gw in assigned_gws.items()}
    for r in gw_evals:
        gw = r["gw"]
        ck = gw_to_chip.get(gw)
        if ck:
            icon, lbl = meta_labels[ck]
            r["recommended_chip"] = f"{icon} {lbl}"
            recommended_schedule.append({
                "gw": gw,
                "deadline_short": r["deadline_short"],
                "chip_key": ck,
                "icon": icon,
                "chip_label": lbl,
                "est_score": chip_gw_scores[ck].get(gw, 0.0),
                "reason": chip_gw_reasons[ck].get(gw, ""),
                "expiring": any(k == ck for k, _ in expiring_avail)
            })
        else:
            r["recommended_chip"] = "— Spar / Vanlig bytte"

    # Beste individuelle GW per chip
    best_gw_per_chip = {}
    for ck in ["wildcard", "freehit", "bboost", "3xc"]:
        if not avail_map.get(ck):
            continue
        stop_ev = int(chips_info.get(ck, {}).get("stop_event", 38))
        cand_gws = [r["gw"] for r in gw_evals if r["gw"] <= stop_ev]
        if cand_gws:
            assigned_gw = assigned_gws.get(ck)
            bgw = assigned_gw if assigned_gw else max(cand_gws, key=lambda g: chip_gw_scores[ck].get(g, 0.0))
            best_gw_per_chip[ck] = {
                "best_gw": bgw,
                "score": chip_gw_scores[ck].get(bgw, 0.0),
                "reason": chip_gw_reasons[ck].get(bgw, ""),
            }

    # Hovedanbefaling for NESTE runde (next_gw)
    next_gw_chip = gw_to_chip.get(next_gw)
    expiring_count = len(expiring_avail)
    min_exp_gws = min((max(0, stop_ev - next_gw + 1) for _, stop_ev in expiring_avail), default=99)
    exp_deadline_str = chips_info.get(expiring_avail[0][0], {}).get("stop_deadline_str", "GW 19") if expiring_avail else ""

    if expiring_count > 0 and expiring_count >= min_exp_gws:
        urgency = "critical"
        headline = f"🚨 KRITISK CHIP-FRIST: Du har {expiring_count} chips som utløper ved GW {expiring_avail[0][1]} ({exp_deadline_str}), og kun {min_exp_gws} runder igjen! Du MÅ aktivere en chip allerede i GW {next_gw}."
    elif expiring_count > 0 and expiring_count == min_exp_gws - 1:
        urgency = "high"
        chip_names = ", ".join(meta_labels[k][1] for k, _ in expiring_avail)
        headline = f"⚠️ HASTER FØR NYTTÅR: Du har {expiring_count} ubrukte chips ({chip_names}) som utløper GW {expiring_avail[0][1]} ({exp_deadline_str}), og kun {min_exp_gws} runder igjen (maks 1 chip per runde)!"
    elif expiring_count > 0:
        urgency = "medium"
        chip_names = ", ".join(meta_labels[k][1] for k, _ in expiring_avail)
        headline = f"⏰ PLANLEGG CHIPS: {chip_names} utløper ved GW {expiring_avail[0][1]} ({exp_deadline_str}) — {min_exp_gws} runder igjen."
    else:
        urgency = "normal"
        headline = "✅ Ingen chips som utløper umiddelbart. Se tabellen under for optimal timing."

    return {
        "next_gw": next_gw,
        "avail_map": avail_map,
        "gw_evals": gw_evals,
        "recommended_schedule": recommended_schedule,
        "best_gw_per_chip": best_gw_per_chip,
        "next_gw_chip": next_gw_chip,
        "wc_res": wc_res,
        "fh_res": fh_res,
        "urgency": urgency,
        "headline": headline,
        "expiring_count": expiring_count,
        "min_exp_gws": min_exp_gws if expiring_count > 0 else None,
        "exp_deadline_str": exp_deadline_str,
    }
