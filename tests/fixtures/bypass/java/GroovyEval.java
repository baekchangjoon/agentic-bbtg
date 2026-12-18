// expect: script-engine
class GroovyEval {
  void t() throws Exception {
    groovy.util.Eval.me("'id'.execute()");
  }
}
