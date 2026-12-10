from copy import deepcopy
from decimal import Decimal
from io import BytesIO
from openpyxl import load_workbook
from sqlalchemy import text
from app.services.sort_utils import item_variation_sort_key, variation_sort_key
from app.purchasing_v4 import purchase_documents, vendor_documents, purchasing_controls
from test_purchasing_v4_worksheets import engine, template, pytestmark

PAIRS = [
    ("Juice Head Arctic Menthol", "6mg"),
    ("Juice Head Flex Freeze 50k Disposable", "White Peach Raspberry"),
    ("Juice Head Orange Mango", "12mg"),
    ("Juice Head Arctic Menthol", "3mg"),
    ("Juice Head Flex Freeze 50k Disposable", "Miami Mint"),
    *[("Juice Head Orange Mango", s) for s in ("50mg","3mg","35mg","0mg","25mg","6mg")],
    ("Juice Head Watermelon Strawberry Freeze", "*6mg"),
    ("Juice Head Watermelon Strawberry Freeze", "*3mg"),
]
def key(pair):
    return item_variation_sort_key(item_name=pair[0],variation_name=pair[1])

def test_product_flavor_then_strength_including_decorated_and_embedded_strengths():
    rows=sorted(PAIRS,key=key)
    assert rows[:2]==[("Juice Head Arctic Menthol","3mg"),("Juice Head Arctic Menthol","6mg")]
    assert [v for n,v in rows if "Flex Freeze" in n]==["Miami Mint","White Peach Raspberry"]
    assert [v for n,v in rows if n.endswith("Orange Mango")]==["0mg","3mg","6mg","12mg","25mg","35mg","50mg"]
    assert [v for n,v in rows if n.endswith("Strawberry Freeze")]==["*3mg","*6mg"]
    assert sorted(["12mg","0mg","3mg","6mg"],key=variation_sort_key)==["0mg","3mg","6mg","12mg"]
    assert sorted([("Liquid 12mg","Peach"),("Liquid 3mg","Peach")],key=key)[0][0]=="Liquid 3mg"
    assert sorted([("Liquid","Peach 6mg"),("Liquid","Apple 12mg"),("Liquid","Peach 3mg")],key=key)==[("Liquid","Apple 12mg"),("Liquid","Peach 3mg"),("Liquid","Peach 6mg")]
    assert key(("Product","50k"))!=key(("Product","50mg"))
    assert key(("Product","")) and key((None,None))

def test_purchase_previews_pdf_and_vendor_exports_preserve_source_and_totals():
    lines=[dict(product=n,variation=v,sku=str(i),vendor_sku=None,pack_size=1,units=i+1,unit_cost="1.25") for i,(n,v) in enumerate(PAIRS)]
    document=dict(number="PO sort review",date="2026-12-10",vendor="Streamline",purchaser="Erupted Vapor LTD",ship_to="Fixture",draft=False,currency="USD",note="Saved authorized quantities.",disclaimer="",lines=lines)
    original=deepcopy(document)
    result=purchase_documents.finish(document)
    assert document==original
    assert [(r["product"],r["variation"]) for r in result["lines"]]==sorted(PAIRS,key=key)
    assert result["total_units"]==sum(r["units"] for r in lines)
    assert result["total_cost"]==Decimal("1.25")*result["total_units"]
    content=purchase_documents.pdf_bytes(result)
    assert content.startswith(b"%PDF")
    projection=dict(schema="v4-vendor-document/1",kind="PO",number="PO sort review",issued_at="2026-12-10T12:00:00+00:00",purchaser="Erupted",supplier="Streamline",ship_to="Fixture",
        lines=[{k:v for k,v in dict(r,packs=r["units"]).items() if k in vendor_documents.LINE} for r in lines])
    before=deepcopy(projection)
    book=load_workbook(BytesIO(vendor_documents.xlsx_bytes(projection)))
    pairs=[(r[2],r[3]) for r in list(book.active.values)[8:-1]]
    assert pairs==sorted(PAIRS,key=key)
    assert projection==before
    assert vendor_documents.pdf_bytes(projection).startswith(b"%PDF")

def test_management_product_order_applies_numeric_strengths_before_pagination(engine):
    terms=purchasing_controls.product_order_terms()
    values=",".join("(:p"+str(i)+",:v"+str(i)+")" for i in range(len(PAIRS)))
    params={k:value for i,pair in enumerate(PAIRS) for k,value in zip(("p"+str(i),"v"+str(i)),pair)}
    with engine.connect() as c:
        sql="SELECT product,variation FROM (VALUES "+values+") AS r(product,variation) ORDER BY "+",".join(t+" ASC" for t in terms)
        rows=[tuple(r) for r in c.execute(text(sql),params)]
        assert rows==sorted(PAIRS,key=key)
        assert [tuple(r) for r in c.execute(text(sql+" LIMIT 3 OFFSET 2"),params)]==rows[2:5]
