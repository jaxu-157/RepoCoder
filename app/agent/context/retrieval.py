"""Rank fusion across lexical, symbol and local latent semantic matches."""
from collections import Counter
from math import log
import os
import re
from time import perf_counter

from app.agent.context.index import index
from app.persistence.local import key, digest, store

GROUPS = ("登录 登入 login signin authenticate authentication", "密码 password credential",
          "用户 user account", "缓存 cache memoize", "记忆 memory remember", "撤销 undo restore rollback",
          "异常 错误 exception error failure", "权限 审批 approval permission", "上下文 context",
          "检索 搜索 search retrieve retrieval", "任务 task job", "工具 tool tools", "测试 test tests",
          "会话 session thread", "接口 api endpoint", "超时 timeout", "配置 settings config")


def terms(text, expand=False):
    text = re.sub(r"([a-z])([A-Z])",r"\1 \2",text).lower()
    result = set(re.findall(r"[a-z][a-z0-9]+|\d{2,}",text))
    for s in re.findall(r"[\u3400-\u9fff]+",text):
        result.update(s[i:i+2] for i in range(len(s)-1))
    if expand:
        for group in GROUPS:
            words = group.split()
            if result.intersection(words):
                result.update(words)
    return result


def _vectors(root, chunks, tokens, query, idf):
    # Small, local LSA embeddings. Fit on a bounded vocabulary and reuse the
    # document matrix until the underlying source revisions change.
    import numpy as np
    import io
    repo = key(root)
    signature = digest("\n".join(dict.fromkeys(c["path"]+c["version"] for c in chunks)).encode())
    vocab = sorted(idf, key=lambda t:(-idf[t],t))
    common = [t for t in vocab if idf[t]<log((len(tokens)+1)/2)+1]
    words = (common[::-1][:350]+vocab[:150])
    word_id = {w:i for i,w in enumerate(dict.fromkeys(words))}
    def vector(bag):
        v = np.zeros(len(word_id),dtype=np.float32)
        for w in bag:
            if w in word_id:
                v[word_id[w]] = idf[w]
        return v / max(float(np.linalg.norm(v)),1e-8)
    q = vector(query)
    if not q.any():
        return np.zeros(len(tokens))
    with store() as conn:
        row = conn.execute("SELECT vector FROM vectors WHERE repo=? AND model=? AND hash=?",
                           (repo,"lsa-1",signature)).fetchone()
    if row:
        with np.load(io.BytesIO(row[0]), allow_pickle=False) as data:
            docs, basis = data["docs"], data["basis"]
    else:
        tf = np.stack([vector(t) for t in tokens])
        # Randomized low-rank projection avoids a full corpus-sized SVD.
        k = min(48,*tf.shape)
        rand = np.random.default_rng(13).standard_normal((tf.shape[1],k)).astype("f")
        sample = tf @ rand
        orth,_ = np.linalg.qr(sample)
        _,_,basis = np.linalg.svd(orth.T @ tf,full_matrices=False)
        docs = tf @ basis.T
        docs /= np.maximum(np.linalg.norm(docs,axis=1,keepdims=True),1e-8)
        buf = io.BytesIO()
        np.savez(buf, docs=docs,basis=basis)
        with store() as conn:
            conn.execute("INSERT OR REPLACE INTO vectors VALUES(?,?,?,?)",
                         (repo,"lsa-1",signature,buf.getvalue()))
    q = basis @ q
    return docs @ (q / max(float(np.linalg.norm(q)),1e-8))


def _embeddings(root, chunks, query):
    """Only used after explicit opt-in for this specific repository."""
    import numpy as np
    from openai import OpenAI
    repo = key(root)
    endpoint = os.environ["REPOCODER_EMBEDDING_URL"]
    model = os.environ["REPOCODER_EMBEDDING_MODEL"]
    if not os.getenv("REPOCODER_EMBEDDING_ROOT") or key(os.environ["REPOCODER_EMBEDDING_ROOT"]) != repo:
        raise ValueError("repository not enabled for embedding")
    namespace = digest((endpoint+"\n"+model).encode())
    texts = [c["path"]+"\n"+c["symbol"]+"\n"+c["text"] for c in chunks]
    ids = [digest(t.encode()) for t in texts]
    with store() as conn:
        vectors = {r[0]:np.frombuffer(r[1],dtype="<f4") for r in conn.execute(
            "SELECT hash,vector FROM vectors WHERE repo=? AND model=?", (repo,namespace))}
    missing = {h:t for h,t in zip(ids,texts) if h not in vectors}
    if len(missing)>int(os.environ.get("REPOCODER_EMBEDDING_MAX_CHUNKS","256")):
        raise ValueError("embedding budget exceeded")
    with OpenAI(base_url=endpoint,api_key=os.getenv("REPOCODER_EMBEDDING_KEY","local"),
                max_retries=0,timeout=15) as client:
        def encode(batch):
            response = client.embeddings.create(model=model,input=batch,encoding_format="float")
            rows = sorted(response.data,key=lambda r:r.index)
            if [r.index for r in rows]!=list(range(len(batch))):
                raise ValueError("incomplete embedding result")
            matrix = np.array([r.embedding for r in rows],dtype="<f4")
            if matrix.ndim!=2 or not np.isfinite(matrix).all():
                raise ValueError("invalid embedding")
            return matrix/np.maximum(np.linalg.norm(matrix,axis=1,keepdims=True),1e-8)
        q = encode([query[:3000]])[0]
        pending = list(missing)
        for start in range(0,len(pending),16):
            keys = pending[start:start+16]
            batch = encode([missing[h] for h in keys])
            with store() as conn:
                conn.executemany("INSERT OR REPLACE INTO vectors VALUES(?,?,?,?)",
                    [(repo,namespace,h,v.tobytes()) for h,v in zip(keys,batch)])
            vectors.update(zip(keys,batch))
    return np.stack([vectors[h] for h in ids]) @ q


def search(root, query, limit=8, mode="hybrid", path=""):
    started = perf_counter()
    chunks,limited = index(root)
    clean_path = (path or "").replace("\\", "/").strip().lstrip("./")
    if clean_path:
        chunks = [c for c in chunks if c["path"] == clean_path or c["path"].startswith(clean_path.rstrip("/") + "/")]
    query_terms = terms(query[:3000],True)
    if not chunks or not query_terms:
        return {"results":[], "limited":limited, "channels":[]}
    tokens = [terms(c["path"]+" "+c["symbol"]+" "+c["text"]) for c in chunks]
    df = Counter(w for bag in tokens for w in bag)
    idf = {w:log((len(tokens)+1)/(n+1))+1 for w,n in df.items()}
    literal = terms(query)
    channels = {"lexical":[sum(idf[t] for t in bag & literal) for bag in tokens]}
    if mode != "lexical":
        channels["symbol"] = [sum(idf.get(t,1) for t in terms(c["symbol"]+" "+c["path"]) & query_terms)
                              for c in chunks]
    vector = os.getenv("REPOCODER_VECTOR","local")
    fallback = ""
    if mode=="hybrid" and vector=="openai":
        try:
            channels["embedding"] = _embeddings(root,chunks,query)
        except Exception as error:
            fallback = f"配置的向量服务不可用（{type(error).__name__}），使用本地 LSA"
    if mode=="hybrid" and vector!="off" and "embedding" not in channels:
        channels["lsa"] = _vectors(root,chunks,tokens,query_terms,idf)
    scores = Counter()
    ranks = {}
    for name, values in channels.items():
        for rank,i in enumerate(sorted(range(len(values)),key=values.__getitem__,reverse=True)[:50],1):
            if values[i] <= (0.12 if name in ("lsa","embedding") else 0):
                break
            ranks.setdefault(i,{})[name] = rank
            scores[i] += 1/(18+rank)
    results, seen = [],set()
    for i,_ in scores.most_common():
        c=chunks[i]
        identity = (c["path"], c["symbol"], c["text"])
        if identity in seen:
            continue
        seen.add(identity)
        snippet = c["text"]
        end = c["end"]
        if (len(snippet)<1600 and i+1<len(chunks) and chunks[i+1]["path"]==c["path"]
                and chunks[i+1]["symbol"]==c["symbol"]
                and chunks[i+1]["start"]==end+1):
            snippet += "\n"+chunks[i+1]["text"]
            end = chunks[i+1]["end"]
        results.append({**c,"text":snippet[:3200],"end":end,"ranks":ranks[i]})
        if len(results)>=max(1,min(limit,20)):
            break
    return {"results":results,"limited":limited,"channels":list(channels),"fallback":fallback,
            "latency_ms":round((perf_counter()-started)*1000)}
