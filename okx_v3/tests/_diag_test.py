import os
import sys
print("__file__=", __file__)
print("dirname2=", os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
print("sys.path[:4]=", sys.path[:4])
try:
    import execution.instrument_rules as m
    print("IMPORT_OK", m.__file__)
except Exception as e:
    print("IMPORT_FAIL", repr(e))
def test_x():
    assert True
