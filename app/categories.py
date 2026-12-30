"""Explainable title rules for role families, shared by SQL filtering and API labels.

Roles can belong to multiple families. These describe work, not the employer's industry.
Keep expressions compatible with both Python and PostgreSQL regular expressions.
"""
import re

CATEGORIES = {
    'ai_ml': (
        'AI / Machine Learning',
        r'(machine learning|artificial intelligence|deep learning|nlp|natural language|'
        r'computer vision|reinforcement learning|generative ai|genai|applied scientist|'
        r'research scientist|research engineer|ml engineer|mlops|ml infra|ml platform|'
        r'ml systems|ai engineer|ai researcher|ai scientist|llm engineer|foundation model|'
        r'post[ -]?training|pre[ -]?training|inference engineer|model training|'
        r'alignment researcher|((ai|ml|llm).{0,35}(engineer|scientist|researcher|architect|'
        r'developer|modeling|infra|systems|inference|training|robotics|kernel|gpu|cuda))|'
        r'((software|data|platform|systems|applied|research|staff|senior|principal|lead|'
        r'junior|entry|full[ -]?stack|back[ -]?end).{0,35}(ai|ml|llm)))',
    ),
    'software': ('Software Engineering', r'software|swe|developer|programmer|full[ -]?stack|front[ -]?end|'
                 r'back[ -]?end|mobile engineer|ios engineer|android engineer|web engineer'),
    'data_analysis': ('Data Analysis / BI', r'data analyst|analytics|business intelligence|bi analyst|'
                      r'bi engineer|reporting analyst|business analyst'),
    'data_science': ('Data Science', r'data scien(tist|ce)'),
    'data_engineering': ('Data Engineering', r'data engineer|data platform|database|etl|data architect'),
    'devops_cloud': ('DevOps / Cloud / Infrastructure', r'devops|sre|site reliability|cloud|infrastructure|'
                     r'platform engineer|systems engineer|system engineer|network engineer'),
    'security': ('Cybersecurity', r'security|cyber|soc analyst|penetration test'),
    'qa': ('QA / Testing', r'qa|quality assurance|test engineer|sdet|software test'),
    'product': ('Product / Project Management', r'product manager|product owner|program manager|'
                r'project manager|scrum master'),
    'design': ('Design / UX', r'designer|ux|ui|user experience|user research'),
    'hardware': ('Hardware / Electrical / Mechanical', r'hardware|electrical|electronics|mechanical|'
                 r'firmware|embedded|robotics|semiconductor'),
    'sales': ('Sales / Business Development', r'sales|account executive|business development|'
              r'account manager|solutions engineer|solution engineer'),
    'marketing': ('Marketing / Communications', r'marketing|communications|public relations|'
                  r'copywriter|content strategist|seo'),
    'finance': ('Finance / Accounting', r'finance|financial|accountant|accounting|audit|tax|bookkeep|controller'),
    'hr': ('HR / Recruiting', r'recruiter|recruiting|recruitment|human resources|people operations|hr|talent'),
    'operations': ('Operations / Supply Chain', r'operations|supply chain|logistics|warehouse|procurement|'
                   r'manufacturing|production operator'),
    'healthcare': ('Healthcare', r'nurse|nursing|rn|lpn|physician|clinical|therapist|pharmacist|'
                   r'medical|health aide|caregiver|social worker|case manager'),
    'support': ('Customer Support / Success', r'customer support|customer success|customer service|'
                r'technical support|help desk|service desk'),
    'education': ('Education', r'teacher|teaching|instructor|professor|educator|tutor'),
    'legal': ('Legal', r'attorney|lawyer|paralegal|legal|counsel'),
    'trades': ('Trades / Field Services', r'technician|electrician|plumber|mechanic|hvac|carpenter|'
               r'construction|field service|driver'),
}

# Negative guards prevent non-ML titles (e.g., AI Marketing Manager, Frontend Engineer - AI,
# Technical Program Manager - AI, Legal Counsel AI) from polluting technical role feeds.
CATEGORY_EXCLUDES = {
    'ai_ml': (
        r'(^|[^a-z])(marketing|marketer|sales|account executive|account manager|'
        r'business development|bdr|sdr|partnerships?|recruiter|recruiting|talent|'
        r'legal|counsel|attorney|lawyer|policy|compliance|privacy|communications?|'
        r'copywriter|content|brand|social media|events?|community|customer success|'
        r'customer support|solutions? architect|solutions? engineer|forward deployed|'
        r'product manag(?:er|ement)|program manag(?:er|ement)|project manag(?:er|ement)|'
        r'technical program|technical product|'
        r'tpm|product designer|ux|ui|graphic designer|motion|video|creative|'
        r'front[ -]?end|frontend|web developer|ios|android|mobile engineer|'
        r'instructor|educator|annotator|rater|executive assistant|workplace|'
        r'facilities|accounting|controller|treasury|auditor|sales operations|'
        r'finance|enablement|digital imaging)([^a-z]|$)'
    ),
}

PATTERNS = {key: rf'(^|[^a-z])({pattern})([^a-z]|$)' for key, (_, pattern) in CATEGORIES.items()}
COMPILED = {key: re.compile(pattern, re.I) for key, pattern in PATTERNS.items()}
COMPILED_EXCLUDES = {key: re.compile(pattern, re.I) for key, pattern in CATEGORY_EXCLUDES.items()}


def matches_category(title, category):
    text = title or ''
    if not COMPILED[category].search(text):
        return False
    exclude = COMPILED_EXCLUDES.get(category)
    return not (exclude and exclude.search(text))


def classify(title):
    return [key for key in COMPILED if matches_category(title, key)]


def annotate(rows):
    return [{**row, 'categories': classify(row['title'])} for row in rows]
