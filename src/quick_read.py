"""Read each selected original locally. Resolve eligible uncertainties in one request."""
from . import reader, reading_cloud, goods_review
from .recognition_cloud import CloudError, MAX_GROUP, check_png


class _Group:
    def __init__(self):
        self.images={}
        self.pending=[]
        self.hashes={}

    def digest(self,path,stamp):
        key=(str(path),stamp)
        if key not in self.hashes:
            digest=goods_review.compute_file_sha256(path)
            if reader.version(path)!=stamp:raise ValueError("原件已变")
            self.hashes[key]=digest
        return self.hashes[key]

    @staticmethod
    def wants(page):
        if (not page.crop or len(page.crop)>250000 or page.note or len(page.goods())!=1
                or getattr(page,"size_block",None) or getattr(page,"separate_detail",False)
                or getattr(page,"summary_guard",None) is not None or getattr(page,"totals",None)):
            return False
        word=page.goods()[0]
        match=goods_review.match_line(page.visible)
        return bool(match and word.text==page.visible and .90<=word.score<=1
                    and 180<=word.box[1]<865 and word.box[3]<=865
                    and (word.score<.95 or getattr(page,"small_print",False) or not match["qty"].isdigit()))

    def stage(self,r,d,page):
        try:
            check_png(page.crop)
        except CloudError:
            d.cloud_status="未调用 · 商品裁片不能安全分离"
            return d.reject("请核对原件")
        if page.crop not in self.images:
            if len(self.images)>=MAX_GROUP:
                d.cloud_status=f"未调用 · 一次最多 {MAX_GROUP} 张不同裁片"
                return d.reject("本批只作本机核对，请核对未识别页")
            self.images[page.crop]=len(self.images)
        self.pending.append((r,d,page,self.images[page.crop]))
        return d

    def resolve(self,api,token,stop,db):
        if not self.pending:return

        def current():
            try:
                return all(db.document_page_matches(d.ver) and reader.version(r.source_path)==d.source_stat
                           and reader.fingerprint(r)==d.stamp for r,d,_,_ in self.pending)
            except (OSError,ValueError):
                return False

        images=list(self.images)
        try:
            held=api.earlier_images(images) if len(images)>1 else set()
        except Exception:
            for _,d,_,_ in self.pending:
                d.cloud_status="未调用 · 无法核实历史请求"
                d.reject("合并识图账本待核")
            return
        # An identical full request may use the exact session cache. When
        # there is new work, omit held members rather than losing the batch.
        if held and len(held)<len(images):
            remap={i:n for n,i in enumerate(i for i in range(len(images)) if i not in held)}
            remaining=[]
            for r,d,page,i in self.pending:
                if i in held:
                    d.cloud_status="未调用 · 有历史请求，未重发"
                    d.reject("裁片已有回执或结果未明，请先核对")
                else:
                    remaining.append((r,d,page,remap[i]))
            self.pending=remaining
            images=[images[i] for i in remap]
        first=self.pending[0][1]
        before,cached=api.activity()
        replies=api.received()
        accepted=[]
        try:
            check=reading_cloud.Permission(api,token,stop,current)
            if check.is_set():raise CloudError("面单或授权已变")
            answers=api.verify_many(images,cancel=check,generation=token[0])
            if check.is_set():raise CloudError("面单或授权已变，未采纳")
            if len(answers)!=len(images):raise CloudError("回包数量不符")
            # Validate every ID, printed line and field against its own page before
            # exposing *any* suggestion. A shifted response cannot change a neighbour.
            names={goods_review.match_line(pg.visible)["name"] for _,_,pg,_ in self.pending}
            disputed=None
            for r,d,page,index in self.pending:
                answer=answers[index]
                if answer["qty"] is None:
                    # The prompt asks for null on an unreadable quantity. Only
                    # an exact, independent match on the printed unknown line
                    # can isolate this hold without trusting a shifted reply.
                    word=goods_review.match_line(page.visible)
                    if (not word or word["qty"].isdigit() or answer["line"]!=page.visible
                            or answer["name"]!=word["name"]
                            or (answer["spec"] or "")!=(word["spec"] or "")):
                        raise CloudError("未确定数量的商品行不符，请逐行核对")
                    d.cloud_status="合并识图 · 数量仍不清楚"
                    d.reject("数量未确定，请按原件核对")
                    continue
                word=goods_review.match_line(page.visible)
                if getattr(page,"small_print",False) and answer["name"]!=word["name"]:
                    # Isolate a single ambiguous name only. A second disagreement
                    # or a neighbour's name could indicate a shifted batch.
                    goods_review.validate(answer["line"],answer["line"],answer)
                    if (disputed not in (None,index) or answer["name"] in names
                            or (answer["spec"] or "")!=(word["spec"] or "")
                            or str(answer["qty"])!=word["qty"]):
                        raise CloudError("商品行不符，请逐行核对")
                    disputed=index
                    d.cloud_status="合并识图 · 小字品名不一致"
                    d.reject("品名不一致，请核对原件")
                    continue
                item=reading_cloud.approved_item(page,answer)
                merged,why=reader.combine(r.items,[reader.Line(item,"")],reader.NAMES)
                if why:raise CloudError("商品与已有记录冲突")
                accepted.append((r,d,page,item,merged))
            if check.is_set():raise CloudError("面单或授权已变，未采纳")
        except Exception as exc:
            reason=str(exc) if isinstance(exc,CloudError) else "合并识图未完成，请核对原件"
            for _,d,_,_ in self.pending:
                d.blocked=True
                d.cloud_status="合并识图未采纳 · "+reason
                d.reject("商品待核 · "+reason)
            return
        finally:
            sent,hits=api.activity()
            first.attempts=sent-before
            first.cache_hits=hits-cached
            first.responses=api.received()-replies
            first.batch_crops=len(images) if first.attempts or first.cache_hits else 0
            for _,d,_,_ in self.pending:
                d.batch_image=bool(first.attempts or first.cache_hits)
                d.batch_cached=bool(first.cache_hits)
        for r,d,page,item,merged in accepted:
            d.method="Flash 合并识图"
            d.cloud_token=token
            d.cloud_status="合并识图通过" if first.attempts else "会话缓存 · 本次未联网"
            d.evidence.append("逐行核对 · "+reader.display(item,reader.GAPS))
            reader.propose(d,r,merged,reader.Query(quick=True),page,None)


def scan(targets,api,token,cancel,db,progress=None):
    """One operation and cancellation flag, with no per-page network fallback."""
    query=reader.Query(quick=True)
    group=_Group()
    result=[]
    if not api or not token or token!=getattr(api,"reading_token",None):
        token=None
    for r,ver,unique in targets:
        if cancel.is_set():break
        d=reader.read(r,ver,query,None,len(targets)==1,cancel,api=api,token=token,
                      unique=unique,db=db,group=group)
        result.append(d)
        if progress:progress(len(result),len(group.images))
    if not cancel.is_set() and token:
        group.resolve(api,token,cancel,db)
    return result
