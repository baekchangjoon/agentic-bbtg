// expect: script-engine
class ScriptEngineQualified {
    void t() throws Exception {
        new javax.script.ScriptEngineManager().getEngineByName("js").eval("1");
    }
}
