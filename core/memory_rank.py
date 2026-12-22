"""In-process sparse TF-IDF retrieval. No cross-room index or network."""
import math
import re
import unicodedata
from collections import Counter

_SUFFIX = re.compile(r'(?<=[가-힣]{2})(?:에서는|에서도|으로는|에서|에게|까지|부터|으로|은|는|이|가|을|를|의|에|도)$')
_FILLER = {'어떻게','알려줘','알려','해주세요','해줘','관련','대한','다시','뭐야','기억해','찾아줘'}

def normalize(text):
    return unicodedata.normalize('NFKC',text).casefold().strip()

def words(text):
    return [_SUFFIX.sub('',w) for w in re.findall('[가-힣]+|[a-z0-9]+',text)
            if w not in _FILLER and len(w)>1]

def probes(query):
    """Bound database scans independently of query length."""
    tokens = words(normalize(query))
    candidates = [query.strip(), *tokens, *(w[:2] for w in tokens if len(w)>2 and '가'<=w[0]<='힣')]
    return list(dict.fromkeys(candidates))[:5]

def features(text):
    vector = Counter()
    for word in words(text):
        vector[word] += 1
        if len(word)>2 and '가'<=word[0]<='힣':
            vector.update(word[i:i+2] for i in range(len(word)-1))
    return vector

def rank(query, entries):
    """Entries are (name, body, display prefix, max body chars), newest first."""
    query = normalize(query)
    q = features(query)
    docs = []
    df = Counter()
    for name,body,prefix,cap in entries:
        text = normalize(name+' '+body)
        exact = query in text
        vector = features(text)
        if not exact and not q.keys() & vector.keys():
            continue
        df.update(vector.keys())
        docs.append((exact,vector,body,prefix,cap))
    weights = {w: (1+math.log((1+len(docs))/(1+n)))**2 for w,n in df.items()}
    def score(doc):
        exact,vec,*_ = doc
        # Query length is constant across the candidate set.
        dot = sum(weights[w]*q[w]*vec[w] for w in q.keys() & vec.keys())
        norm = math.sqrt(sum(weights[w]*count**2 for w,count in vec.items()))
        return exact, dot/(norm or 1)

    for _,_,body,prefix,cap in sorted(docs,key=score,reverse=True):
        if len(body)>cap:
            if cap <= 0:
                body = ''
            else:
                pos = body.casefold().find(query)
                if pos<0:
                    pos = max((body.casefold().find(w) for w in q), default=0)
                start = min(len(body)-cap,max(0,pos-cap//3))
                if start:
                    keep = max(0, cap - 1)
                    start = min(len(body) - keep, max(0, pos - keep // 3)) if keep else len(body)
                    body = '…' + body[start:start + keep]
                else:
                    body = body[:cap]
        yield prefix+body
