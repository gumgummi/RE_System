"""RE ABSA v2.1 추론기: 리뷰 원문 → [(근거 구절, 항목, 감성)]."""
import json, os
import torch, torch.nn as nn
from transformers import AutoTokenizer, AutoConfig, AutoModel


class _JointABSA(nn.Module):
    def __init__(self, cfg, n_tag, n_asp):
        super().__init__()
        self.enc = AutoModel.from_config(cfg)
        h = cfg.hidden_size
        self.drop = nn.Dropout(0.1)
        self.tag_head = nn.Linear(h, n_tag)
        self.asp_head = nn.Linear(h, n_asp)

    def forward(self, ids, mask):
        x = self.drop(self.enc(input_ids=ids, attention_mask=mask).last_hidden_state)
        return self.tag_head(x), self.asp_head(x)


class REModel:
    def __init__(self, model_dir):
        meta = json.load(open(os.path.join(model_dir, 're_config.json'), encoding='utf-8'))
        self.tags, self.aspects = meta['tags'], meta['aspects']
        self.tok = AutoTokenizer.from_pretrained(model_dir)
        self.model = _JointABSA(AutoConfig.from_pretrained(model_dir), len(self.tags), len(self.aspects))
        self.model.load_state_dict(torch.load(os.path.join(model_dir, 're_absa_v21_restaurant.pt'), map_location='cpu'))
        self.model.eval()
        self.pos_idx = [self.tags.index('B-positive'), self.tags.index('I-positive')]
        self.neg_idx = [self.tags.index('B-negative'), self.tags.index('I-negative')]

    @torch.no_grad()
    def analyze(self, texts, batch_size=32):
        """반환: 리뷰별 {'spans': [...], 'pos': float, 'neg': float}"""
        out = [None] * len(texts)
        encs = [self.tok(t, truncation=True, max_length=256, return_offsets_mapping=True) for t in texts]
        order = sorted(range(len(texts)), key=lambda k: len(encs[k]['input_ids']))
        for i in range(0, len(order), batch_size):
            ids = order[i:i + batch_size]
            L = max(len(encs[k]['input_ids']) for k in ids)
            x = torch.tensor([encs[k]['input_ids'] + [self.tok.pad_token_id] * (L - len(encs[k]['input_ids'])) for k in ids])
            m = torch.tensor([[1] * len(encs[k]['input_ids']) + [0] * (L - len(encs[k]['input_ids'])) for k in ids])
            lt, la = self.model(x, m)
            pt, pa = lt.softmax(-1), la.softmax(-1)
            for j, ri in enumerate(ids):
                off = encs[ri]['offset_mapping']
                valid = [k for k, (a, b) in enumerate(off) if a != b]
                tg = pt[j].argmax(-1).tolist()
                spans, cur = [], None
                for k in valid:
                    t = self.tags[tg[k]]
                    if t == 'O' or t.startswith('B-') or (cur and t[2:] != cur['pol']):
                        if cur: spans.append(cur); cur = None
                    if t != 'O':
                        if cur is None: cur = {'s': off[k][0], 'pol': t[2:], 'toks': []}
                        cur['e'] = off[k][1]; cur['toks'].append(k)
                if cur: spans.append(cur)
                res = []
                for c in spans:
                    if c['e'] - c['s'] < 2:      # 1글자 조각은 잡음으로 제거
                        continue
                    ap = pa[j, c['toks']].mean(0)
                    res.append({'start': c['s'], 'end': c['e'], 'text': texts[ri][c['s']:c['e']],
                                'aspect': self.aspects[int(ap.argmax())], 'polarity': c['pol'],
                                'confidence': round(float(pt[j, c['toks']].max(-1).values.mean()), 3)})
                out[ri] = {'spans': res,
                           'pos': round(float(pt[j, valid][:, self.pos_idx].sum()), 3) if valid else 0.0,
                           'neg': round(float(pt[j, valid][:, self.neg_idx].sum()), 3) if valid else 0.0}
        return out
