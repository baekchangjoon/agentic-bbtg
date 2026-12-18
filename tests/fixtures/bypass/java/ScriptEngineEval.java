// expect: script-engine
import javax.script.ScriptEngineManager;
class ScriptEngineEval {
    void t() throws Exception {
        new ScriptEngineManager().getEngineByName("js").eval("1");
    }
}
