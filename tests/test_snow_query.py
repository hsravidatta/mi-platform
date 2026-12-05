from mi.mocks import snow_query as q

ROWS = [
    {"number": "INC0010003", "priority": "1", "cmdb_ci": "sap-s4-prd", "sys_updated_on": "2026-12-05 08:10:00", "parent_incident": ""},
    {"number": "INC0010004", "priority": "2", "cmdb_ci": "cpi-iflow-sfdc-order-to-s4", "sys_updated_on": "2026-12-05 08:11:00", "parent_incident": "INC0010003"},
    {"number": "INC0010005", "priority": "4", "cmdb_ci": "sap-s4-prd", "sys_updated_on": "2026-12-05 08:12:00", "parent_incident": ""},
]


def nums(query):
    return [r["number"] for r in q.apply(ROWS, query)]


def test_equals_value_containing_operator_letters():
    assert nums("number=INC0010003") == ["INC0010003"]


def test_in_and_and():
    assert nums("priorityIN1,2^cmdb_ci=sap-s4-prd") == ["INC0010003"]


def test_or():
    assert nums("number=INC0010003^ORnumber=INC0010005") == ["INC0010003", "INC0010005"]


def test_greater_equal_on_timestamps_and_order():
    assert nums("sys_updated_on>=2026-12-05 08:11:00^ORDERBYDESCsys_updated_on") == ["INC0010005", "INC0010004"]


def test_isempty():
    assert nums("parent_incidentISEMPTY") == ["INC0010003", "INC0010005"]


def test_priority_matrix():
    assert q.priority(1, 1) == "1" and q.priority(2, 1) == "2" and q.priority(3, 2) == "4"
