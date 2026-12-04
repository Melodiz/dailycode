// Adaptive 36-key prompt generator (a-z + 0-9) for natural typing without sequential repeats.
export const LETTERS = Array.from('abcdefghijklmnopqrstuvwxyz');
export const DIGITS = Array.from('0123456789');
export const ALL_36 = [...LETTERS, ...DIGITS];

const CHAR_TO_CODE = new Map([
  ...LETTERS.map(ch => [ch, 'Key' + ch.toUpperCase()]),
  ...DIGITS.map(ch => [ch, 'Digit' + ch]),
  [' ', 'Space'],
]);

const CODE_TO_CHAR = new Map(Array.from(CHAR_TO_CODE, ([ch, code]) => [code, ch]));

export function getTargetKeys(mode) {
  if (mode === 'letters' || mode === 'text') return [...LETTERS];
  if (mode === 'digits') return [...DIGITS];
  return [...ALL_36];
}

// ~200 everyday English words (2-8 chars) for natural Monkeytype-style text evaluation.
export const MONKEYTYPE_WORDS = [
  'the', 'be', 'to', 'of', 'and', 'a', 'in', 'that', 'have', 'it',
  'for', 'not', 'on', 'with', 'he', 'as', 'you', 'do', 'at', 'this',
  'but', 'his', 'by', 'from', 'they', 'we', 'say', 'her', 'she', 'or',
  'an', 'will', 'my', 'one', 'all', 'would', 'there', 'their', 'what', 'so',
  'up', 'out', 'if', 'about', 'who', 'get', 'which', 'go', 'me', 'when',
  'make', 'can', 'like', 'time', 'no', 'just', 'him', 'know', 'take', 'into',
  'year', 'your', 'good', 'some', 'could', 'them', 'see', 'other', 'than', 'then',
  'now', 'look', 'only', 'come', 'its', 'over', 'think', 'also', 'back', 'after',
  'use', 'two', 'how', 'our', 'work', 'first', 'well', 'way', 'even', 'new',
  'want', 'any', 'these', 'give', 'day', 'most', 'us', 'made', 'find', 'here',
  'many', 'must', 'long', 'down', 'should', 'call', 'world', 'still', 'try', 'last',
  'ask', 'need', 'feel', 'three', 'state', 'never', 'become', 'high', 'really', 'right',
  'keep', 'great', 'same', 'mean', 'old', 'while', 'start', 'might', 'show', 'every',
  'place', 'hold', 'turn', 'move', 'live', 'help', 'line', 'set', 'put', 'end',
  'does', 'much', 'before', 'large', 'must', 'home', 'under', 'water', 'room', 'write',
  'small', 'study', 'learn', 'plant', 'cover', 'food', 'sun', 'four', 'thought', 'let',
  'city', 'tree', 'cross', 'farm', 'hard', 'story', 'saw', 'far', 'sea', 'draw',
  'left', 'late', 'run', 'while', 'press', 'close', 'night', 'real', 'life', 'few',
  'north', 'open', 'seem', 'next', 'white', 'begin', 'walk', 'paper', 'group', 'often',
  'always', 'music', 'those', 'both', 'mark', 'book', 'letter', 'until', 'mile', 'river',
];

export function charToCode(char) {
  if (typeof char !== 'string' || !char.length) return null;
  return CHAR_TO_CODE.get(char.toLowerCase()) || null;
}

export function codeToChar(code) {
  return CODE_TO_CHAR.get(code) || null;
}

// Curated lowercase English word bank (3-9 chars, >= 15 words per letter a-z).
export const WORD_BANK = [
  // Heavy q / z / x / j / k / v / w / y / b / f coverage + balanced natural English
  'quiz', 'quick', 'quiet', 'quilt', 'quite', 'quote', 'query', 'quest', 'equip', 'equal',
  'squad', 'squib', 'squid', 'squat', 'liquid', 'quartz', 'quack', 'quake', 'qualm', 'quark',
  'queer', 'quell', 'quench', 'quirk', 'quiver', 'quota', 'sequel', 'square', 'squeak', 'torque',
  'jazz', 'jazzi', 'jazzy', 'jeep', 'jerk', 'jest', 'jilt', 'jinx', 'jive', 'jobs',
  'jockey', 'jovial', 'joyful', 'judge', 'juice', 'juicy', 'jumbo', 'jump', 'jumpy', 'jungle',
  'junior', 'junk', 'junky', 'juror', 'just', 'adjust', 'banjo', 'enjoy', 'major', 'object',
  'project', 'reject', 'subject', 'jacket', 'jaguar', 'jarred', 'jargon', 'jaunt', 'jaws', 'jelly',
  'zero', 'zest', 'zesty', 'zigzag', 'zinc', 'zing', 'zippy', 'zone', 'zoned', 'zoom',
  'blaze', 'breeze', 'bronze', 'buzz', 'buzzy', 'craze', 'crazy', 'daze', 'dozen', 'drizzle',
  'faze', 'fizz', 'fizzy', 'freeze', 'frozen', 'fuzzy', 'gaze', 'glaze', 'graze', 'haze',
  'hazy', 'maze', 'ooze', 'ozone', 'pizza', 'plaza', 'prize', 'puzzle', 'razor', 'seize',
  'size', 'sizzle', 'snooze', 'squeeze', 'topaz', 'waltz', 'wizard', 'zebra', 'zenith', 'zephyr',
  'apex', 'axle', 'boxer', 'boxing', 'complex', 'convex', 'duplex', 'exact', 'exam', 'excel',
  'exile', 'exist', 'exit', 'expand', 'expect', 'export', 'expose', 'extend', 'extra', 'faxed',
  'fix', 'fixed', 'fixer', 'flex', 'flux', 'foxy', 'galaxy', 'index', 'influx', 'jukebox',
  'luxury', 'matrix', 'max', 'maxim', 'mixer', 'next', 'onyx', 'oxide', 'oxygen', 'pixel',
  'pixie', 'prefix', 'proxy', 'relax', 'six', 'sixth', 'sixty', 'tax', 'taxi', 'text',
  'toxic', 'tuxedo', 'vex', 'vortex', 'wax', 'waxed', 'waxy', 'xerox',
  'kayak', 'kebab', 'keep', 'keeper', 'kelp', 'kennel', 'kept', 'kernel', 'kettle', 'keyed',
  'khaki', 'kick', 'kicked', 'kid', 'kidney', 'kind', 'kindle', 'kindly', 'king', 'kiosk',
  'kite', 'kitten', 'knack', 'knead', 'kneel', 'knew', 'knife', 'knight', 'knit', 'knob',
  'knock', 'knot', 'know', 'known', 'koala', 'kudos', 'awkward', 'backup', 'baked', 'baker',
  'bark', 'basket', 'blank', 'blink', 'block', 'book', 'brake', 'break', 'brick', 'brisk',
  'brook', 'bucket', 'buckle', 'bulk', 'bunk', 'cake', 'chalk', 'cheek', 'chick', 'clerk',
  'click', 'cloak', 'clock', 'cork', 'crack', 'crank', 'creek', 'crook', 'dark', 'desk',
  'disk', 'dock', 'drink', 'duck', 'dusk', 'flake', 'flask', 'flock', 'folk', 'fork',
  'frank', 'freak', 'frisk', 'funky', 'hawk', 'hike', 'hiker', 'hook', 'husk', 'ink',
  'junket', 'lank', 'lark', 'leak', 'like', 'link', 'lock', 'look', 'luck', 'lucky',
  'make', 'mark', 'mask', 'milk', 'mink', 'mock', 'monk', 'muck', 'murky', 'neck',
  'oak', 'pack', 'park', 'peak', 'peek', 'pick', 'pike', 'pink', 'plank', 'pluck',
  'poke', 'pork', 'prank', 'puck', 'punk', 'rack', 'rank', 'reckon', 'risk', 'risky',
  'rock', 'rocky', 'rook', 'sack', 'sake', 'sank', 'seek', 'shack', 'shake', 'shark',
  'shock', 'shrink', 'silk', 'sink', 'skate', 'sketch', 'skill', 'skim', 'skin', 'skip',
  'skirt', 'skull', 'skunk', 'slack', 'sleek', 'slick', 'smoke', 'snack', 'snake', 'snuck',
  'soak', 'sock', 'spark', 'speak', 'speck', 'spike', 'spoke', 'spook', 'stack', 'stalk',
  'stark', 'steak', 'stick', 'stock', 'stork', 'struck', 'stuck', 'sunk', 'tack', 'take',
  'talk', 'tank', 'task', 'thank', 'thick', 'think', 'tick', 'tock', 'took', 'track',
  'trek', 'trick', 'truck', 'trunk', 'tuck', 'tusk', 'wake', 'walk', 'weak', 'week',
  'wick', 'wink', 'work', 'wreck', 'yank', 'yolk',
  'valve', 'vamp', 'van', 'vane', 'vanish', 'vanity', 'vapor', 'vary', 'vast', 'vault',
  'veal', 'vector', 'veer', 'veil', 'vein', 'velvet', 'vendor', 'venom', 'vent', 'venue',
  'verb', 'verge', 'verify', 'verse', 'very', 'vessel', 'vest', 'veto', 'vial', 'vibe',
  'victim', 'victor', 'video', 'view', 'vigil', 'vigor', 'vile', 'villa', 'vine', 'vinyl',
  'viola', 'violet', 'viper', 'viral', 'virtue', 'virus', 'visa', 'vision', 'visit', 'visor',
  'vista', 'visual', 'vital', 'vivid', 'vocal', 'vodka', 'vogue', 'voice', 'void', 'volt',
  'volume', 'vote', 'voter', 'vouch', 'vow', 'vowel', 'voyage', 'vulcan', 'woven', 'envy',
  'wafer', 'waffle', 'wage', 'wagon', 'waist', 'wait', 'waive', 'waken', 'wallet', 'walnut',
  'walrus', 'wander', 'wane', 'want', 'ward', 'warm', 'warmth', 'warn', 'warp', 'wary',
  'wash', 'wasp', 'waste', 'watch', 'water', 'wave', 'waver', 'wealth', 'weapon', 'wear',
  'weary', 'weave', 'wedge', 'weed', 'weird', 'welcome', 'weld', 'well', 'went', 'west',
  'whale', 'wharf', 'wheat', 'wheel', 'when', 'where', 'which', 'whiff', 'while', 'whim',
  'whine', 'whip', 'whirl', 'whisk', 'white', 'whole', 'whoop', 'whose', 'wide', 'widen',
  'widow', 'width', 'wield', 'wife', 'wild', 'will', 'willow', 'wilt', 'wily', 'wimp',
  'win', 'wince', 'winch', 'wind', 'window', 'wine', 'wing', 'winner', 'winter', 'wipe',
  'wire', 'wisdom', 'wise', 'wish', 'wisp', 'wit', 'witch', 'with', 'wither', 'wizardry',
  'wobble', 'woke', 'wolf', 'woman', 'womb', 'won', 'wonder', 'wood', 'wooden', 'wool',
  'word', 'wordy', 'world', 'worm', 'worn', 'worry', 'worse', 'worst', 'worth', 'would',
  'wound', 'wrap', 'wrath', 'wreath', 'wren', 'wrench', 'wrest', 'wring', 'wrist', 'write',
  'wrong', 'wrote', 'wry',
  'yacht', 'yak', 'yam', 'yard', 'yarn', 'yawn', 'year', 'yearly', 'yeast', 'yell',
  'yellow', 'yelp', 'yes', 'yet', 'yield', 'yoga', 'yogurt', 'yonder', 'young', 'youth',
  'yucca', 'yummy', 'byway', 'canyon', 'coyote', 'crypt', 'cycle', 'dry', 'dynamic', 'flying',
  'glyph', 'gym', 'hybrid', 'hymn', 'hyper', 'ivory', 'layer', 'lyric', 'mayor', 'mystery',
  'myth', 'nylon', 'pylon', 'pyramid', 'python', 'rhythm', 'royal', 'rye', 'shy', 'spy',
  'style', 'symbol', 'sync', 'syntax', 'syrup', 'system', 'type', 'typical', 'tyrant',
  'fabric', 'fable', 'face', 'facet', 'fact', 'factor', 'fade', 'fail', 'faint', 'fair',
  'fairy', 'faith', 'fake', 'fall', 'false', 'fame', 'family', 'fancy', 'fang', 'far',
  'farm', 'fast', 'fatal', 'father', 'fault', 'favor', 'fawn', 'fear', 'feast', 'feat',
  'feed', 'feel', 'feign', 'fell', 'fellow', 'felt', 'fence', 'fend', 'fern', 'ferry',
  'fetal', 'fetch', 'feud', 'fever', 'few', 'fiber', 'field', 'fiend', 'fierce', 'fifteen',
  'fifth', 'fifty', 'fig', 'fight', 'figure', 'file', 'fill', 'film', 'filter', 'final',
  'find', 'fine', 'finger', 'finish', 'finite', 'fir', 'fire', 'firm', 'first', 'fish',
  'fist', 'fit', 'five', 'flab', 'flag', 'flair', 'flame', 'flank', 'flap', 'flare',
  'flash', 'flat', 'flavor', 'flaw', 'flea', 'fled', 'flee', 'fleet', 'flesh', 'flew',
  'flick', 'flight', 'flimsy', 'flinch', 'fling', 'flint', 'flip', 'flirt', 'float', 'flood',
  'floor', 'flora', 'floss', 'flour', 'flow', 'flower', 'fluent', 'fluff', 'fluid', 'fluke',
  'flung', 'flunk', 'flush', 'flute', 'fly', 'foam', 'focal', 'focus', 'fog', 'foggy',
  'foil', 'fold', 'follow', 'fond', 'font', 'food', 'fool', 'foot', 'forbid', 'force',
  'ford', 'forest', 'forge', 'forget', 'form', 'formal', 'format', 'former', 'fort', 'forth',
  'forty', 'forum', 'fossil', 'foster', 'fought', 'foul', 'found', 'four', 'fourth', 'fowl',
  'fox', 'frame', 'fraud', 'fray', 'free', 'french', 'fresh', 'friar', 'fridge', 'friend',
  'fright', 'frill', 'fringe', 'frog', 'from', 'front', 'frost', 'frown', 'froze', 'fruit',
  'fry', 'fudge', 'fuel', 'full', 'fume', 'fun', 'fund', 'funnel', 'funny', 'fur',
  'furry', 'fury', 'fuse', 'fusion', 'fuss', 'future',
  'badge', 'badger', 'bagel', 'baker', 'balm', 'bamboo', 'ban', 'band', 'banish', 'bank',
  'banner', 'banter', 'bar', 'barb', 'bare', 'barge', 'barn', 'barrel', 'base', 'basic',
  'basin', 'basis', 'bask', 'batch', 'bath', 'baton', 'batter', 'battle', 'bay', 'beach',
  'beacon', 'bead', 'beak', 'beam', 'bean', 'bear', 'beard', 'beast', 'beat', 'beauty',
  'beaver', 'become', 'bed', 'beef', 'been', 'beer', 'beet', 'before', 'began', 'begin',
  'begun', 'behalf', 'behave', 'behind', 'being', 'belief', 'bell', 'belly', 'belong', 'below',
  'belt', 'bench', 'bend', 'beneath', 'berry', 'beside', 'best', 'bet', 'better', 'beyond',
  'bias', 'bib', 'bible', 'bicep', 'bid', 'bike', 'bile', 'bill', 'bin', 'bind',
  'bingo', 'birch', 'bird', 'birth', 'bison', 'bit', 'bite', 'bitter', 'black', 'blade',
  'blame', 'bland', 'blast', 'bleach', 'bleak', 'bleed', 'blend', 'bless', 'blew', 'blind',
  'bliss', 'blitz', 'bloat', 'blob', 'blond', 'blood', 'bloom', 'blossom', 'blot', 'blouse',
  'blow', 'blue', 'bluff', 'blunt', 'blur', 'blurt', 'blush', 'board', 'boast', 'boat',
  'bob', 'bode', 'body', 'bog', 'boil', 'bold', 'bolt', 'bomb', 'bond', 'bone',
  'bonnet', 'bonus', 'boom', 'boost', 'boot', 'booth', 'border', 'bore', 'born', 'borrow',
  'boss', 'both', 'bother', 'bottle', 'bottom', 'bough', 'bounce', 'bound', 'bow', 'bowl',
  'box', 'boy', 'brace', 'brag', 'braid', 'brain', 'branch', 'brand', 'brass', 'brave',
  'brawl', 'brawn', 'bread', 'breed', 'brew', 'bribe', 'bride', 'bridge', 'brief', 'brig',
  'bright', 'brim', 'brine', 'bring', 'brink', 'broad', 'broil', 'broken', 'broker', 'brood',
  'broom', 'broth', 'brother', 'brought', 'brow', 'brown', 'browse', 'bruise', 'brunch', 'brunt',
  'brush', 'brute', 'bubble', 'buck', 'bud', 'buddy', 'budget', 'buff', 'buffer', 'buffet',
  'bug', 'buggy', 'bugle', 'build', 'built', 'bulb', 'bulge', 'bull', 'bullet', 'bump',
  'bumpy', 'bun', 'bunch', 'bundle', 'bunker', 'bunny', 'buoy', 'burden', 'bureau', 'burger',
  'burial', 'burlap', 'burn', 'burp', 'burr', 'burrow', 'burst', 'bury', 'bus', 'bush',
  'bust', 'busy', 'but', 'butcher', 'butter', 'button', 'buy', 'buyer',
  'amber', 'anchor', 'angle', 'apple', 'apron', 'arch', 'arena', 'argon', 'armor', 'arrow',
  'atlas', 'audio', 'author', 'autumn', 'avenue', 'award', 'bacon', 'cabin', 'cable', 'cactus',
  'camel', 'camera', 'canal', 'candle', 'candy', 'canon', 'canvas', 'caper', 'carbon', 'cargo',
  'carpet', 'carrot', 'carve', 'castle', 'casual', 'cedar', 'cellar', 'center', 'cereal', 'chain',
  'chair', 'champ', 'chance', 'change', 'chaos', 'chapel', 'charge', 'charm', 'chart', 'chase',
  'cheap', 'cheat', 'check', 'cheer', 'chess', 'chest', 'chief', 'child', 'chill', 'chime',
  'china', 'chirp', 'choice', 'choir', 'choke', 'chord', 'chore', 'chosen', 'chunk', 'churn',
  'cider', 'cigar', 'cinema', 'circle', 'circus', 'citrus', 'civic', 'civil', 'claim', 'clamp',
  'clang', 'clasp', 'class', 'clause', 'clean', 'clear', 'cleft', 'clever', 'cliff', 'climb',
  'cling', 'clinic', 'clip', 'closet', 'cloth', 'cloud', 'clove', 'clover', 'clown', 'club',
  'cluck', 'clue', 'clump', 'clung', 'cluster', 'clutch', 'coach', 'coast', 'cobra', 'cocoa',
  'coffee', 'coil', 'coin', 'collar', 'color', 'column', 'comb', 'combat', 'combo', 'comet',
  'comic', 'comma', 'common', 'compact', 'copper', 'coral', 'corner', 'cosmos', 'cotton', 'couch',
  'cough', 'could', 'count', 'county', 'couple', 'coupon', 'course', 'court', 'cousin', 'cover',
  'covet', 'cozy', 'cradle', 'craft', 'cramp', 'crane', 'crash', 'crate', 'crave', 'crawl',
  'crayon', 'cream', 'crease', 'create', 'credit', 'creed', 'creep', 'crept', 'crest', 'crew',
  'crib', 'crick', 'crime', 'crimp', 'crisp', 'critic', 'croak', 'croft', 'crop', 'cross',
  'crouch', 'crow', 'crowd', 'crown', 'crude', 'cruel', 'cruise', 'crumb', 'crunch', 'crush',
  'crust', 'cubic', 'cuddle', 'cuff', 'cult', 'cup', 'cupid', 'curb', 'curd', 'cure',
  'curfew', 'curl', 'curry', 'curse', 'curve', 'cushion', 'custom', 'cut', 'cute',
  'dagger', 'daily', 'dairy', 'daisy', 'damp', 'dance', 'dandy', 'danger', 'daring', 'dart',
  'dash', 'data', 'date', 'dawn', 'day', 'deal', 'dean', 'dear', 'debate', 'debit',
  'debt', 'decade', 'decay', 'decent', 'decide', 'deck', 'decor', 'decoy', 'deed', 'deep',
  'deer', 'defeat', 'defend', 'define', 'degree', 'delay', 'delete', 'delta', 'deluxe', 'demand',
  'demo', 'denim', 'dense', 'dental', 'deny', 'depart', 'depend', 'deploy', 'depot', 'depth',
  'derive', 'desert', 'design', 'desire', 'detail', 'detect', 'detour', 'device', 'devil', 'devise',
  'devote', 'dial', 'diary', 'dice', 'diet', 'differ', 'digest', 'digit', 'dime', 'dimly',
  'diner', 'dingy', 'dinner', 'dip', 'direct', 'dirt', 'dirty', 'disc', 'disco', 'dish',
  'dismal', 'diva', 'dive', 'diver', 'divide', 'divine', 'dodge', 'doing', 'doll', 'dollar',
  'domain', 'dome', 'donate', 'done', 'donkey', 'donor', 'donut', 'doom', 'door', 'dose',
  'dot', 'double', 'doubt', 'dough', 'dove', 'down', 'dowry', 'draft', 'drag', 'dragon',
  'drain', 'drake', 'drama', 'drank', 'drape', 'draw', 'drawer', 'dread', 'dream', 'dress',
  'drew', 'drift', 'drill', 'drip', 'drive', 'driven', 'driver', 'drone', 'drool', 'droop',
  'drop', 'drove', 'drown', 'drug', 'drum', 'drunk', 'dryer', 'dual', 'duel', 'duet',
  'duke', 'dull', 'dumb', 'dummy', 'dump', 'dune', 'dunk', 'dust', 'dusty', 'duty',
  'dwarf', 'dwell', 'dying',
  'eager', 'eagle', 'early', 'earn', 'earth', 'ease', 'easel', 'east', 'easy', 'echo',
  'edge', 'edgy', 'edit', 'editor', 'eerie', 'effect', 'effort', 'egg', 'eight', 'either',
  'elbow', 'elder', 'elect', 'elite', 'elm', 'else', 'ember', 'emblem', 'emerge', 'emit',
  'empire', 'employ', 'empty', 'enable', 'enact', 'end', 'ending', 'endure', 'enemy', 'energy',
  'engine', 'enlist', 'enough', 'enrich', 'enroll', 'ensure', 'enter', 'entire', 'entity', 'entry',
  'epoch', 'erase', 'erect', 'erode', 'error', 'erupt', 'escape', 'essay', 'estate', 'etch',
  'ether', 'ethic', 'evade', 'even', 'event', 'ever', 'every', 'evict', 'evil', 'evoke',
  'evolve', 'glacier', 'glade', 'gladly', 'glance', 'gland', 'glare', 'glass', 'gleam', 'glean',
  'glide', 'glint', 'glisten', 'glitch', 'globe', 'gloom', 'glory', 'gloss', 'glove', 'glow',
  'glue', 'glum', 'gnat', 'gnaw', 'gnome', 'goal', 'goat', 'goblin', 'gold', 'golden',
  'golf', 'gong', 'good', 'goose', 'gorge', 'gospel', 'gossip', 'got', 'gourd', 'govern',
  'gown', 'grab', 'grace', 'grade', 'graft', 'grain', 'grand', 'grant', 'grape', 'graph',
  'grasp', 'grass', 'grate', 'grave', 'gravel', 'gravy', 'gray', 'grease', 'great', 'greed',
  'green', 'greet', 'grew', 'grid', 'grief', 'grill', 'grim', 'grime', 'grin', 'grind',
  'grip', 'grit', 'groan', 'grocer', 'groin', 'groom', 'groove', 'grope', 'gross', 'ground',
  'group', 'grout', 'grove', 'grow', 'growl', 'grown', 'growth', 'grub', 'grudge', 'gruel',
  'gruff', 'grump', 'grunt', 'guard', 'guess', 'guest', 'guide', 'guild', 'guilt', 'guise',
  'guitar', 'gulf', 'gull', 'gulp', 'gum', 'gun', 'guru', 'gush', 'gust', 'gusto',
  'gut', 'gutter', 'habit', 'harbor', 'harvest', 'haste', 'hatch', 'haven', 'heart', 'heavy',
  'hedge', 'helium', 'helmet', 'herald', 'heron', 'hidden', 'hollow', 'honest', 'honey', 'honor',
  'horizon', 'hornet', 'horror', 'hotel', 'hound', 'hover', 'human', 'humble', 'humid', 'humor',
  'hunger', 'hunter', 'hurdle', 'hurry', 'island', 'issue', 'item', 'ladder', 'lagoon', 'lantern',
  'laptop', 'latch', 'latter', 'launch', 'lavish', 'layout', 'leader', 'league', 'learn', 'ledge',
  'legacy', 'legend', 'lemon', 'length', 'lesson', 'letter', 'level', 'lever', 'lichen', 'lifted',
  'limit', 'linen', 'linger', 'listen', 'little', 'lively', 'liver', 'lizard', 'local', 'locker',
  'locust', 'lodge', 'logic', 'lonely', 'lounge', 'loyal', 'lucid', 'lumber', 'lunar', 'lunch',
  'lunge', 'magnet', 'maiden', 'manage', 'mango', 'manner', 'mantel', 'manual', 'maple', 'marble',
  'margin', 'marine', 'market', 'marvel', 'master', 'matter', 'meadow', 'medal', 'medium', 'melody',
  'melon', 'member', 'memory', 'mental', 'mentor', 'mercy', 'merge', 'merit', 'merry', 'metal',
  'meter', 'method', 'metric', 'middle', 'mighty', 'mimic', 'mineral', 'mingle', 'minor', 'mint',
  'minute', 'mirror', 'mirth', 'mister', 'mobile', 'model', 'modern', 'modest', 'modify', 'module',
  'moment', 'monkey', 'month', 'moral', 'mortal', 'mortar', 'mosaic', 'motion', 'motive', 'motor',
  'mound', 'mount', 'mourn', 'mouse', 'mouth', 'muffin', 'mumble', 'muscle', 'museum', 'music',
  'mustard', 'mutual', 'napkin', 'narrow', 'nation', 'native', 'nature', 'naval', 'nearby', 'nectar',
  'needle', 'nephew', 'nerve', 'nestle', 'nickel', 'niece', 'night', 'nimble', 'noble', 'nobody',
  'nod', 'noise', 'noisy', 'nomad', 'noodle', 'normal', 'north', 'notch', 'note', 'notice',
  'novel', 'nozzle', 'number', 'nurse', 'nutmeg', 'oasis', 'object', 'obtain', 'ocean', 'octave',
  'offer', 'office', 'offset', 'often', 'olive', 'omega', 'onion', 'online', 'opera', 'optic',
  'option', 'orange', 'orbit', 'orchid', 'order', 'organ', 'orient', 'origin', 'ornate', 'other',
  'otter', 'ounce', 'outer', 'outfit', 'outlet', 'output', 'outrun', 'oval', 'oven', 'over',
  'owl', 'owner', 'oxford', 'pacific', 'paddle', 'palace', 'pallet', 'panther', 'paper', 'parade',
  'parcel', 'parent', 'parish', 'parka', 'parlor', 'parrot', 'parse', 'partly', 'party', 'patch',
  'patent', 'patrol', 'patron', 'pause', 'pavement', 'pebble', 'pedal', 'pelican', 'pencil', 'people',
  'pepper', 'period', 'permit', 'person', 'petal', 'petrol', 'phase', 'phone', 'photo', 'phrase',
  'piano', 'pickle', 'picnic', 'picture', 'piece', 'pigeon', 'pillar', 'pillow', 'pilot', 'pinch',
  'pine', 'pioneer', 'pirate', 'pistol', 'pitch', 'pivot', 'planet', 'plasma', 'plate', 'platter',
  'player', 'plaza', 'plead', 'please', 'pledge', 'plenty', 'pliers', 'plight', 'plough', 'plume',
  'plump', 'plunge', 'plural', 'plus', 'pocket', 'poem', 'poet', 'point', 'poise', 'poison',
  'polar', 'policy', 'polish', 'polite', 'pollen', 'ponder', 'pony', 'pool', 'poor', 'poplar',
  'porch', 'portal', 'porter', 'portion', 'poster', 'potato', 'potion', 'pouch', 'pound', 'pour',
  'powder', 'power', 'praise', 'pram', 'prawn', 'pray', 'preach', 'prefer', 'press', 'pretty',
  'price', 'pride', 'priest', 'prime', 'prince', 'print', 'prior', 'prism', 'prison', 'private',
  'probe', 'profit', 'prompt', 'prone', 'prong', 'proof', 'proper', 'prose', 'proton', 'proud',
  'prove', 'prowl', 'prune', 'public', 'puddle', 'puff', 'pull', 'pulp', 'pulse', 'pump',
  'punch', 'pupil', 'puppy', 'pure', 'purge', 'purple', 'purse', 'pursue', 'push', 'putt',
  'rabbit', 'radar', 'radio', 'radish', 'radius', 'raffle', 'rag', 'rage', 'raid', 'rail',
  'rain', 'raise', 'rally', 'ramble', 'ramp', 'ranch', 'random', 'range', 'rapid', 'rare',
  'rascal', 'rash', 'rate', 'rather', 'ratio', 'rattle', 'raven', 'raw', 'ray', 'react',
  'read', 'ready', 'real', 'realm', 'reap', 'rear', 'reason', 'rebel', 'recall', 'recent',
  'recipe', 'record', 'rector', 'red', 'reduce', 'reed', 'reef', 'reel', 'refer', 'reform',
  'refuge', 'refund', 'refuse', 'regain', 'regard', 'regime', 'region', 'regret', 'reign', 'relay',
  'relic', 'relief', 'relive', 'rely', 'remain', 'remark', 'remedy', 'remind', 'remote', 'remove',
  'render', 'renew', 'rent', 'repair', 'repeat', 'reply', 'report', 'rescue', 'resend', 'reside',
  'resign', 'resist', 'resort', 'result', 'resume', 'retail', 'retain', 'retire', 'return', 'reveal',
  'reverb', 'review', 'revise', 'revive', 'reward', 'ribbon', 'rice', 'rich', 'rid', 'ridden',
  'riddle', 'ride', 'rider', 'ridge', 'rifle', 'right', 'rigid', 'rim', 'ring', 'rinse',
  'riot', 'ripe', 'ripen', 'ripple', 'rise', 'risen', 'ritual', 'rival', 'river', 'road',
  'roam', 'roar', 'roast', 'robe', 'robin', 'robot', 'robust', 'rocket', 'rod', 'rode',
  'rodeo', 'rogue', 'role', 'roll', 'roman', 'romp', 'roof', 'room', 'roost', 'root',
  'rope', 'rose', 'roster', 'rotary', 'rotate', 'rotten', 'rough', 'round', 'route', 'rover',
  'row', 'rubber', 'rubble', 'ruby', 'rudder', 'rude', 'rug', 'rugby', 'ruin', 'rule',
  'ruler', 'rumble', 'rumor', 'run', 'rung', 'runner', 'runway', 'rural', 'rush', 'rust',
  'rustic', 'rusty', 'saddle', 'safari', 'safe', 'safety', 'sage', 'sail', 'saint', 'salad',
  'salary', 'salmon', 'salon', 'salt', 'salute', 'sample', 'sand', 'sandal', 'sane', 'sap',
  'satin', 'satire', 'sauce', 'saucer', 'sauna', 'savage', 'save', 'savor', 'saw', 'scale',
  'scalp', 'scan', 'scar', 'scarce', 'scare', 'scarf', 'scene', 'scent', 'scheme', 'school',
  'science', 'scoop', 'scope', 'score', 'scorn', 'scout', 'scowl', 'scrap', 'scrape', 'scream',
  'screen', 'screw', 'script', 'scroll', 'scrub', 'scuba', 'seal', 'seam', 'search', 'season',
  'seat', 'second', 'secret', 'sector', 'secure', 'sedan', 'seed', 'seem', 'seen', 'segment',
  'select', 'self', 'sell', 'seller', 'senate', 'send', 'senior', 'sense', 'sensor', 'sent',
  'series', 'sermon', 'serve', 'server', 'settle', 'seven', 'severe', 'sew', 'shade', 'shadow',
  'shaft', 'shall', 'shallow', 'shame', 'shape', 'share', 'sharp', 'shave', 'shawl', 'sheaf',
  'shear', 'shed', 'sheen', 'sheep', 'sheer', 'sheet', 'shelf', 'shell', 'shelter', 'shield',
  'shift', 'shine', 'shiny', 'ship', 'shirt', 'shiver', 'shoe', 'shone', 'shook', 'shoot',
  'shop', 'shore', 'short', 'shot', 'should', 'shout', 'shove', 'shovel', 'show', 'shower',
  'shred', 'shrewd', 'shriek', 'shrine', 'shrug', 'shuck', 'shun', 'shut', 'shutter', 'shuttle',
  'sibling', 'sick', 'side', 'siege', 'sift', 'sigh', 'sight', 'sign', 'signal', 'silent',
  'silver', 'simple', 'simply', 'since', 'sinew', 'sing', 'single', 'siren', 'sister', 'sit',
  'site', 'sketchy', 'skillful', 'slang', 'slant', 'slap', 'slash', 'slate', 'slave', 'sled',
  'sleep', 'sleet', 'sleeve', 'slice', 'slide', 'slight', 'slim', 'slime', 'sling', 'slip',
  'slit', 'sliver', 'slogan', 'slope', 'slot', 'slow', 'slug', 'slump', 'slung', 'slur',
  'slurp', 'slush', 'sly', 'small', 'smart', 'smash', 'smear', 'smell', 'smelt', 'smile',
  'smirk', 'smith', 'smock', 'smog', 'smooth', 'smudge', 'snag', 'snail', 'snap', 'snare',
  'snarl', 'snatch', 'sneak', 'sneer', 'sneeze', 'sniff', 'snip', 'snob', 'snoop', 'snore',
  'snort', 'snout', 'snow', 'snowy', 'snub', 'snug', 'soap', 'soar', 'sob', 'sober',
  'social', 'socket', 'soda', 'sofa', 'soft', 'soil', 'solar', 'sold', 'sole', 'solemn',
  'solid', 'solo', 'solve', 'some', 'sonar', 'song', 'sonic', 'soon', 'soothe', 'sorry',
  'sort', 'soul', 'sound', 'soup', 'sour', 'source', 'south', 'sow', 'space', 'spade',
  'span', 'spare', 'sparrow', 'sparse', 'spasm', 'spawn', 'spear', 'speech', 'speed', 'spell',
  'spend', 'spent', 'sphere', 'spice', 'spicy', 'spider', 'spill', 'spin', 'spinal', 'spine',
  'spiral', 'spirit', 'spite', 'splash', 'split', 'spoil', 'spoken', 'sponge', 'sponsor', 'spoon',
  'sport', 'spot', 'spouse', 'spout', 'sprain', 'sprang', 'sprawl', 'spray', 'spread', 'spree',
  'sprig', 'spring', 'sprint', 'sprout', 'spruce', 'sprung', 'spud', 'spun', 'spur', 'spurn',
  'spurt', 'stable', 'staff', 'stage', 'stain', 'stair', 'stake', 'stale', 'stall', 'stamp',
  'stand', 'stanza', 'staple', 'star', 'stare', 'start', 'starve', 'state', 'static', 'statue',
  'status', 'stay', 'steady', 'steal', 'steam', 'steel', 'steep', 'steer', 'stem', 'step',
  'stereo', 'stern', 'stew', 'stiff', 'still', 'stilt', 'sting', 'stink', 'stint', 'stir',
  'stitch', 'stoic', 'stoke', 'stole', 'stomp', 'stone', 'stony', 'stood', 'stool', 'stoop',
  'stop', 'store', 'storm', 'story', 'stout', 'stove', 'stow', 'strap', 'straw', 'stray',
  'streak', 'stream', 'street', 'stress', 'strict', 'stride', 'strife', 'strike', 'string', 'strip',
  'stripe', 'strive', 'strode', 'stroke', 'stroll', 'strong', 'strove', 'strum', 'strung', 'strut',
  'stub', 'stucco', 'stud', 'studio', 'study', 'stuff', 'stump', 'stun', 'stung', 'stunk',
  'stunt', 'suave', 'subtle', 'suburb', 'such', 'sudden', 'suds', 'suffer', 'sugar', 'suit',
  'suite', 'sulfur', 'sulk', 'sum', 'summer', 'summit', 'summon', 'sun', 'sundry', 'sung',
  'sunny', 'sunset', 'super', 'supper', 'supply', 'sure', 'surf', 'surge', 'survey', 'sushi',
  'swab', 'swamp', 'swan', 'swap', 'swarm', 'sway', 'swear', 'sweat', 'sweep', 'sweet',
  'swell', 'swept', 'swift', 'swim', 'swine', 'swing', 'swipe', 'swirl', 'swish', 'switch',
  'swivel', 'swollen', 'swoop', 'sword', 'swore', 'sworn', 'swung', 'table', 'tablet', 'tackle',
  'tact', 'tag', 'tail', 'tailor', 'talent', 'tame', 'tamper', 'tandem', 'tang', 'tangle',
  'tap', 'tape', 'taper', 'tar', 'target', 'tariff', 'tart', 'taste', 'tasty', 'tatter',
  'taunt', 'tavern', 'tawny', 'teach', 'team', 'tear', 'tease', 'tech', 'teddy', 'teen',
  'teeth', 'tell', 'temper', 'temple', 'tempo', 'tempt', 'ten', 'tenant', 'tend', 'tender',
  'tennis', 'tenor', 'tense', 'tent', 'tenth', 'term', 'terms', 'terrace', 'terror', 'test',
  'tether', 'thankful', 'thaw', 'theft', 'their', 'theme', 'then', 'theory', 'there', 'these',
  'thesis', 'they', 'thief', 'thigh', 'thin', 'thing', 'third', 'thirst', 'this', 'thorn',
  'those', 'though', 'thread', 'threat', 'three', 'threw', 'thrift', 'thrill', 'thrive', 'throat',
  'throb', 'throne', 'throng', 'throw', 'thrown', 'thrush', 'thrust', 'thud', 'thug', 'thumb',
  'thump', 'thunder', 'thus', 'thyme', 'ticket', 'tidal', 'tide', 'tidy', 'tie', 'tier',
  'tiger', 'tight', 'tile', 'till', 'tilt', 'timber', 'time', 'timid', 'tin', 'tinge',
  'tinker', 'tinsel', 'tint', 'tiny', 'tip', 'tiptoe', 'tire', 'tissue', 'title', 'toast',
  'today', 'toe', 'toffee', 'toggle', 'toil', 'token', 'told', 'toll', 'tomato', 'tomb',
  'tone', 'tongs', 'tongue', 'tonic', 'too', 'tool', 'toot', 'tooth', 'top', 'topic',
  'torch', 'tore', 'torn', 'torso', 'tort', 'toss', 'total', 'totem', 'touch', 'tough',
  'tour', 'tow', 'toward', 'towel', 'tower', 'town', 'toy', 'trace', 'tract', 'trade',
  'trail', 'train', 'trait', 'tram', 'tramp', 'trance', 'trap', 'trash', 'travel', 'tray',
  'tread', 'treat', 'tree', 'trend', 'trial', 'tribe', 'trifle', 'trim', 'trio', 'trip',
  'triple', 'trite', 'troll', 'troop', 'trophy', 'trot', 'trout', 'truce', 'true', 'truly',
  'trump', 'trust', 'truth', 'try', 'tub', 'tube', 'tuft', 'tug', 'tulip', 'tumble',
  'tummy', 'tumor', 'tuna', 'tune', 'tuner', 'tunic', 'tunnel', 'turban', 'turbo', 'turf',
  'turkey', 'turn', 'turnip', 'turret', 'turtle', 'tutor', 'tutu', 'tux', 'twang', 'tweak',
  'tweed', 'tweet', 'twelve', 'twenty', 'twice', 'twig', 'twin', 'twine', 'twirl', 'twist',
  'two', 'tycoon', 'udder', 'ugly', 'ulcer', 'ultra', 'umbra', 'umpire', 'unable', 'uncle',
  'under', 'undid', 'undo', 'undue', 'uneasy', 'unfair', 'unfit', 'unfold', 'unify', 'union',
  'unique', 'unit', 'unite', 'unity', 'unjust', 'unkind', 'unless', 'unlike', 'unload', 'unlock',
  'unpack', 'unpaid', 'unrest', 'unsafe', 'unseen', 'unsung', 'until', 'untold', 'untrue', 'unused',
  'unveil', 'unwell', 'unwind', 'upbeat', 'update', 'upheld', 'uphill', 'uphold', 'upkeep', 'upload',
  'upon', 'upper', 'uproar', 'uproot', 'upset', 'upshot', 'uptake', 'uptown', 'upward', 'urban',
  'urge', 'urgent', 'urine', 'urn', 'usage', 'use', 'useful', 'user', 'usher', 'usual',
  'usurp', 'utter',
];

function isBadDigitToken(token) {
  for (let i = 0; i <= token.length - 3; i++) {
    const a = Number(token[i]);
    const b = Number(token[i + 1]);
    const c = Number(token[i + 2]);
    if (a === b && b === c) return true;
    if (b === a + 1 && c === b + 1) return true;
    if (b === a - 1 && c === b - 1) return true;
  }
  return false;
}

export function generateDigitToken(deficits, rng = Math.random, excludeSet = new Set()) {
  const positiveDigits = DIGITS.filter(d => (deficits[d] || 0) > 0);
  for (let attempt = 0; attempt < 60; attempt++) {
    const len = rng() < 0.72 ? 4 : 5;
    let token = '';
    for (let i = 0; i < len; i++) {
      let pool = DIGITS;
      if (positiveDigits.length && rng() < 0.85) {
        const weighted = [];
        for (const d of positiveDigits) {
          const w = Math.min(8, Math.max(1, Math.ceil(deficits[d] || 1)));
          for (let k = 0; k < w; k++) weighted.push(d);
        }
        pool = weighted;
      }
      token += pool[Math.floor(rng() * pool.length)];
    }
    if (!isBadDigitToken(token) && !excludeSet.has(token)) return token;
  }
  // Safe deterministic fallback if random attempts collide
  for (const fallback of ['4829', '7391', '6048', '9257', '1740', '8362']) {
    if (!excludeSet.has(fallback)) return fallback;
  }
  return '5924';
}

function scoreWord(word, tempDeficit) {
  let score = 0;
  for (const ch of word) {
    const d = tempDeficit[ch] || 0;
    score += d > 0 ? 10 + 2 * d : -0.15;
  }
  return score / Math.pow(word.length, 0.35);
}

function pickWordToken(tempDeficit, excludeSet, rng) {
  let candidates = WORD_BANK.filter(w => !excludeSet.has(w));
  if (!candidates.length) candidates = WORD_BANK;
  const hasLetterDeficit = LETTERS.some(ch => (tempDeficit[ch] || 0) > 0);
  if (!hasLetterDeficit) {
    return candidates[Math.floor(rng() * candidates.length)];
  }
  const scored = candidates.map(word => ({ word, score: scoreWord(word, tempDeficit) }));
  scored.sort((a, b) => b.score - a.score);
  const topK = scored.slice(0, Math.min(5, scored.length));
  return topK[Math.floor(rng() * topK.length)].word;
}

function applyTokenToDeficit(token, tempDeficit) {
  for (const ch of token) {
    if ((tempDeficit[ch] || 0) > 0) tempDeficit[ch] -= 1;
  }
}

function reseedGroupDeficit(keys, counts, tempDeficit, margin = 3) {
  const minCount = Math.min(...keys.map(k => counts[k] || 0));
  for (const k of keys) {
    tempDeficit[k] = Math.max(0, minCount + margin - (counts[k] || 0));
  }
}

export function generatePrompt({
  mode = '36-key',
  counts = {},
  quota = 25,
  recentTokens = [],
  tokenCount = 7,
  rng = Math.random,
} = {}) {
  const tempDeficit = {};
  for (const k of ALL_36) {
    tempDeficit[k] = Math.max(0, quota - (counts[k] || 0));
  }

  const letterDeficit = LETTERS.reduce((acc, k) => acc + tempDeficit[k], 0);
  const digitDeficit = DIGITS.reduce((acc, k) => acc + tempDeficit[k], 0);

  if (letterDeficit === 0) reseedGroupDeficit(LETTERS, counts, tempDeficit);
  if (digitDeficit === 0) reseedGroupDeficit(DIGITS, counts, tempDeficit);

  const excludeSet = new Set(recentTokens.slice(-15));
  const tokens = [];

  if (mode === 'digits') {
    const n = Math.max(5, tokenCount);
    for (let i = 0; i < n; i++) {
      const tok = generateDigitToken(tempDeficit, rng, excludeSet);
      tokens.push(tok);
      excludeSet.add(tok);
      applyTokenToDeficit(tok, tempDeficit);
    }
    return { text: tokens.join(' '), tokens, kind: 'digits' };
  }

  if (mode === 'text') {
    const count = Math.max(6, tokenCount);
    let prev = recentTokens[recentTokens.length - 1] || '';
    for (let i = 0; i < count; i++) {
      let cand = MONKEYTYPE_WORDS[Math.floor(rng() * MONKEYTYPE_WORDS.length)];
      let tries = 0;
      while ((cand === prev || excludeSet.has(cand)) && tries < 25) {
        cand = MONKEYTYPE_WORDS[Math.floor(rng() * MONKEYTYPE_WORDS.length)];
        tries++;
      }
      tokens.push(cand);
      excludeSet.add(cand);
      prev = cand;
    }
    return { text: tokens.join(' '), tokens, kind: 'monkeytype' };
  }

  if (mode === 'letters') {
    for (let i = 0; i < tokenCount; i++) {
      const tok = pickWordToken(tempDeficit, excludeSet, rng);
      tokens.push(tok);
      excludeSet.add(tok);
      applyTokenToDeficit(tok, tempDeficit);
    }
    return { text: tokens.join(' '), tokens, kind: 'words' };
  }

  // 36-key mixed mode: interleave word and digit chunks proportional to original deficits
  let digitSlots;
  if (letterDeficit === 0 && digitDeficit === 0) {
    digitSlots = 2;
  } else if (letterDeficit === 0) {
    digitSlots = tokenCount;
  } else if (digitDeficit === 0) {
    digitSlots = 0;
  } else {
    const raw = Math.round((tokenCount * digitDeficit) / (letterDeficit + digitDeficit));
    digitSlots = Math.max(1, Math.min(tokenCount - 1, raw));
  }

  // Spread digit slots evenly across the prompt
  const isDigitSlot = new Array(tokenCount).fill(false);
  if (digitSlots === tokenCount) {
    isDigitSlot.fill(true);
  } else if (digitSlots > 0) {
    for (let k = 0; k < digitSlots; k++) {
      const pos = Math.min(tokenCount - 1, Math.floor(((k + 0.5) * tokenCount) / digitSlots));
      isDigitSlot[pos] = true;
    }
  }

  for (let i = 0; i < tokenCount; i++) {
    const tok = isDigitSlot[i]
      ? generateDigitToken(tempDeficit, rng, excludeSet)
      : pickWordToken(tempDeficit, excludeSet, rng);
    tokens.push(tok);
    excludeSet.add(tok);
    applyTokenToDeficit(tok, tempDeficit);
  }

  const kind = digitSlots === 0 ? 'words' : digitSlots === tokenCount ? 'digits' : 'mixed';
  return { text: tokens.join(' '), tokens, kind };
}
