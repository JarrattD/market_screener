"""Evidence for distinguishing a healthy no-match result from missing upstream data."""


class ScanCoverage:
    # An empty inventory with material data gaps is not evidence of no matches.
    # This floor does not alter financial filters or exclude any non-empty result.
    MIN_USABLE_FRACTION = 0.5

    def __init__(self, symbols, *, source_inventory_known=False):
        self.requested_symbols = set(symbols)
        self.returned_symbols = set()
        self.usable_profiles = set()
        self.stages = {}
        self.source_inventory_known = source_inventory_known

    def profile(self, profile):
        if not isinstance(profile, dict):
            return None
        symbol = profile.get('symbol')
        if not isinstance(symbol, str) or symbol not in self.requested_symbols:
            return None
        self.returned_symbols.add(symbol)
        return symbol

    def begin(self, name, candidates):
        self.stages[name] = [len(candidates), set()]

    def usable(self, name, symbol):
        self.stages[name][1].add(symbol)

    def note(self, remaining):
        print(f"Profiles: {len(self.requested_symbols)} requested, "
              f"{len(self.returned_symbols)} returned, {len(self.usable_profiles)} usable")
        for name, (requested, usable) in self.stages.items():
            print(f"{name}: {requested} candidates, {len(usable)} usable inputs")
        print(f"Qualifying rows: {remaining}")

    def evidence(self):
        return {
            'policy': 'usable-inputs-v1',
            'cooldown_exhausted_universe': self.source_inventory_known and not self.requested_symbols,
            'profiles': [len(self.requested_symbols), len(self.usable_profiles)],
            'stages': {name: [requested, len(usable)]
                       for name, (requested, usable) in self.stages.items()},
        }

    def verified_empty(self):
        return valid_empty_evidence(self.evidence())


def valid_empty_evidence(evidence):
    if not isinstance(evidence, dict) or evidence.get('policy') != 'usable-inputs-v1':
        return False
    stage_counts = evidence.get('stages')
    if not isinstance(stage_counts, dict):
        return False
    counts = [evidence.get('profiles'), *stage_counts.values()]
    if not all(isinstance(pair, list) and len(pair) == 2 and
               all(type(n) is int for n in pair) and 0 <= pair[1] <= pair[0] for pair in counts):
        return False
    if counts[0][0] == 0:
        return evidence.get('cooldown_exhausted_universe') is True and not any(pair[0] for pair in counts)
    if not stage_counts:
        return False
    return all(not requested or usable / requested >= ScanCoverage.MIN_USABLE_FRACTION
               for requested, usable in counts)
