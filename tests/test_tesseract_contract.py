import sys,types,unittest,importlib.util
from unittest.mock import patch
config=types.ModuleType('app.config');config.settings=lambda:types.SimpleNamespace(ocr_backend='tesseract');original_config=sys.modules.get('app.config');sys.modules['app.config']=config
spec=importlib.util.spec_from_file_location('adapter', str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'app/ocr.py'));m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
if original_config is None: sys.modules.pop("app.config",None)
else: sys.modules["app.config"]=original_config
class AdapterTests(unittest.TestCase):
 def test_tsv_contract(self):
  tsv=b'level\tleft\ttop\twidth\theight\tconf\ttext\n5\t10\t20\t30\t40\t95\tword\n5\t0\t0\t0\t0\t-1\t\n'
  with patch('subprocess.run',return_value=types.SimpleNamespace(stdout=tsv)) as run,patch('subprocess.check_output',return_value='tesseract 5.5.0\n'):
   text,meta=m.recognize(b'png',2)
  self.assertEqual(text,'word');self.assertEqual(meta['blocks'][0],{'text':'word','confidence':.95,'box':[[10,20],[40,20],[40,60],[10,60]],'page':2});self.assertEqual(meta['model'],'rus+eng');self.assertEqual(run.call_args.args[0],['tesseract','stdin','stdout','-l','rus+eng','tsv'])
 def test_errors_are_not_silently_successful(self):
  with patch('subprocess.run',side_effect=TimeoutError),self.assertRaises(TimeoutError):m.recognize(b'png')
if __name__ == "__main__":
 unittest.main()
