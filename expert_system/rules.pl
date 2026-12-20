% expert_system/rules.pl
% CloudOptima - Stateless cloud resource eligibility knowledge base.
%
% Public predicates:
%   allowed_tier(+Type, +Traffic, +Uptime, +RamGB, -Tier, -Reason).
%   efficiency_warning(+Uptime, +AvgCpuUtil, +IdleHours, -WarningMsg).
%
% All input arguments must be ground.
% Eligibility describes permitted tiers, not completed server assignments.
% Traffic is validated but does not independently restrict tier eligibility.


% ---------------------------------------------------------------------------
% Input validation
% ---------------------------------------------------------------------------

valid_type(database).
valid_type(api).
valid_type(etl_batch).
valid_type(frontend).

valid_traffic(high).
valid_traffic(medium).
valid_traffic(low).

valid_uptime(critical).
valid_uptime(standard).
valid_uptime(flexible).

valid_workload(Type, Traffic, Uptime, RamGB) :-
    ground([Type, Traffic, Uptime, RamGB]),
    valid_type(Type),
    valid_traffic(Traffic),
    valid_uptime(Uptime),
    number(RamGB),
    RamGB > 0.

valid_efficiency_input(Uptime, AvgCpuUtil, IdleHours) :-
    ground([Uptime, AvgCpuUtil, IdleHours]),
    valid_uptime(Uptime),
    number(AvgCpuUtil),
    AvgCpuUtil >= 0,
    AvgCpuUtil =< 100,
    number(IdleHours),
    IdleHours >= 0,
    IdleHours =< 24.


% ---------------------------------------------------------------------------
% Public tier eligibility predicate
% ---------------------------------------------------------------------------

allowed_tier(Type, Traffic, Uptime, RamGB, Tier, Reason) :-
    valid_workload(Type, Traffic, Uptime, RamGB),
    workload_group(Type, Uptime, RamGB, Group),
    eligible_tier(Group, RamGB, Tier, Reason).


% ---------------------------------------------------------------------------
% Mutually exclusive workload classification
%
% Cuts commit only to the highest-priority applicable rule group.
% Tier enumeration occurs separately, preserving every legitimate answer.
% ---------------------------------------------------------------------------

% Priority 1: Critical databases require exclusive workload placement,
% regardless of their memory requirements.

workload_group(database, critical, _, critical_database) :-
    !.

% Priority 2: All other critical workloads exclude interruptible spot tiers.

workload_group(_, critical, _, other_critical) :-
    !.

% Priority 3: Standard databases permit shared or exclusive placement.

workload_group(database, standard, _, standard_database) :-
    !.

% Priority 4: Only flexible ETL workloads are eligible for spot.

workload_group(etl_batch, flexible, _, flexible_etl) :-
    !.

% Priority 5: Remaining workloads requiring at least 32 GB of RAM.

workload_group(_, _, RamGB, high_memory) :-
    RamGB >= 32,
    !.

% Priority 6: Remaining validated workloads below the memory threshold.

workload_group(_, _, RamGB, remaining_workload) :-
    RamGB < 32.


% ---------------------------------------------------------------------------
% Tier eligibility and explanations
%
% Dedicated represents exclusive workload placement within CloudOptima.
% It does not imply physical cloud hardware tenancy.
%
% Spot capacity is interruptible. A 60-70% discount is illustrative only.
% Actual savings are not guaranteed. Catalog prices must not be discounted
% again by this knowledge base or by downstream cost calculations.
% ---------------------------------------------------------------------------

% Group 1: Critical database.

eligible_tier(critical_database, _, dedicated,
    'Critical databases require dedicated placement for exclusive workload access.').


% Group 2: Other critical workloads.

eligible_tier(other_critical, _, general_purpose,
    'General-purpose capacity is eligible for critical workloads because it avoids interruptible spot placement.').

eligible_tier(other_critical, RamGB, memory_optimized,
    'Memory-optimized capacity is eligible for critical workloads requiring at least 32 GB of RAM.') :-
    RamGB >= 32.


% Group 3: Standard database.

eligible_tier(standard_database, _, general_purpose,
    'Standard databases are eligible for general-purpose capacity.').

eligible_tier(standard_database, _, dedicated,
    'Standard databases are eligible for dedicated placement with exclusive workload access.').

eligible_tier(standard_database, RamGB, memory_optimized,
    'Memory-optimized capacity is eligible for standard databases requiring at least 32 GB of RAM.') :-
    RamGB >= 32.


% Group 4: Flexible ETL.

eligible_tier(flexible_etl, _, spot,
    'Flexible ETL workloads are eligible for interruptible spot capacity, with potential savings dependent on catalog pricing.').

eligible_tier(flexible_etl, _, general_purpose,
    'Flexible ETL workloads are eligible for general-purpose capacity as a non-interruptible option.').

eligible_tier(flexible_etl, RamGB, memory_optimized,
    'Memory-optimized capacity is eligible for flexible ETL workloads requiring at least 32 GB of RAM.') :-
    RamGB >= 32.


% Group 5: Other high-memory workloads.

eligible_tier(high_memory, _, general_purpose,
    'General-purpose capacity is eligible for high-memory workloads when sufficient resources are available.').

eligible_tier(high_memory, _, memory_optimized,
    'Memory-optimized capacity is eligible because the workload requires at least 32 GB of RAM.').


% Group 6: All remaining valid workloads.

eligible_tier(remaining_workload, _, general_purpose,
    'General-purpose capacity is eligible for workloads without specialized tier requirements.').


% ---------------------------------------------------------------------------
% Public resource efficiency warning predicate
%
% Warnings are advisory only.
% No automatic shutdown, resource modification or guaranteed savings.
% Both utilization and idle-hour thresholds must be satisfied.
% ---------------------------------------------------------------------------

efficiency_warning(Uptime, AvgCpuUtil, IdleHours, WarningMsg) :-
    valid_efficiency_input(Uptime, AvgCpuUtil, IdleHours),
    IdleHours >= 12,
    AvgCpuUtil =< 25,
    efficiency_advisory(Uptime, WarningMsg).


% Every qualifying workload receives the over-provisioning advisory.

efficiency_advisory(_,
    'Potential over-provisioning (advisory): schedule verification required before shutdown.').

% Only qualifying flexible workloads receive the additional advisory.

efficiency_advisory(flexible,
    'Conditional night-shutdown candidate (advisory): verify the workload schedule and dependencies before considering shutdown.').


% ---------------------------------------------------------------------------
% Interactive SWI-Prolog sample queries and expected answers
% ---------------------------------------------------------------------------

% Example 1: A critical database with 64 GB of RAM permits dedicated only.
%
% ?- findall(Tier, allowed_tier(database, high, critical, 64, Tier, _), Tiers).
%
% Expected answer:
% Tiers = [dedicated].


% Example 2: A flexible ETL workload at both inclusive warning thresholds.
%
% ?- efficiency_warning(flexible, 25, 12, WarningMsg).
%
% Expected answers on backtracking:
% WarningMsg = 'Potential over-provisioning (advisory): schedule verification required before shutdown.' ;
% WarningMsg = 'Conditional night-shutdown candidate (advisory): verify the workload schedule and dependencies before considering shutdown.'.