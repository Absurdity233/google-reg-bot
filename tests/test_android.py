"""Android 控件树解析与匹配（纯函数，不需要设备）。"""

from __future__ import annotations

from core.android import (
    Node,
    find_clickable_ancestor,
    find_node,
    parse_nodes,
    walk,
)

XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout"
        clickable="false" enabled="true" bounds="[0,0][1080,2400]">
    <node index="0" text="Add account" resource-id="android:id/title"
          class="android.widget.TextView" clickable="false" enabled="true"
          bounds="[100,200][500,260]" />
    <node index="1" text="" content-desc="Next"
          resource-id="com.google.android.gms:id/next"
          class="android.widget.Button" clickable="true" enabled="true"
          bounds="[700,2200][1000,2300]">
      <node index="0" text="Next" resource-id="" class="android.widget.TextView"
            clickable="false" enabled="true" bounds="[760,2230][940,2270]" />
    </node>
  </node>
</hierarchy>"""


def test_parse_tree_shape():
    roots = parse_nodes(XML)
    assert len(roots) == 1
    root = roots[0]
    assert root.cls.endswith("FrameLayout")
    assert len(root.children) == 2
    assert [n.text for n in root.children][0] == "Add account"


def test_bounds_and_center():
    root = parse_nodes(XML)[0]
    btn = root.children[1]
    assert btn.bounds == (700, 2200, 1000, 2300)
    assert btn.center == (850, 2250)


def test_label_prefers_text_then_desc():
    root = parse_nodes(XML)[0]
    assert root.children[0].label == "Add account"
    assert root.children[1].label == "Next"      # text 为空时退到 content-desc


def test_find_by_exact_text():
    nodes = parse_nodes(XML)
    n = find_node(nodes, text="Add account")
    assert n is not None and n.text == "Add account"


def test_find_by_content_desc():
    nodes = parse_nodes(XML)
    assert find_node(nodes, text="Next") is not None


def test_find_by_substring():
    nodes = parse_nodes(XML)
    n = find_node(nodes, contains="account")
    assert n is not None and "account" in n.label.lower()


def test_find_by_resource_id():
    nodes = parse_nodes(XML)
    n = find_node(nodes, res=":id/next")
    assert n is not None and n.res.endswith(":id/next")


def test_find_missing_returns_none():
    nodes = parse_nodes(XML)
    assert find_node(nodes, text="Definitely not here") is None


def test_clickable_ancestor_is_used():
    """可点的是父容器，文字在子节点上 —— 必须点父容器的中心"""
    nodes = parse_nodes(XML)
    child = find_node(nodes, text="Next")
    assert child is not None
    anc = find_clickable_ancestor(child, nodes)
    assert anc.clickable is True
    assert anc.center == (850, 2250)


def test_walk_is_depth_first():
    nodes = parse_nodes(XML)
    labels = [n.label for n in walk(nodes)]
    assert labels[0] == ""            # 根节点无文本
    assert "Add account" in labels
    assert "Next" in labels


def test_disabled_nodes_are_skipped():
    xml = XML.replace(
        'text="Add account" resource-id="android:id/title"\n'
        '          class="android.widget.TextView" clickable="false" enabled="true"',
        'text="Add account" resource-id="android:id/title"\n'
        '          class="android.widget.TextView" clickable="false" enabled="false"',
    )
    nodes = parse_nodes(xml)
    assert find_node(nodes, text="Add account") is None


def test_broken_xml_is_tolerated():
    assert parse_nodes("not xml at all") == []
    assert parse_nodes("") == []


def test_node_defaults():
    n = Node()
    assert n.label == ""
    assert n.clickable is False
    assert n.children == []
