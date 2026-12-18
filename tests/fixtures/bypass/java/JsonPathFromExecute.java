// expect: script-engine
class JsonPathFromExecute {
  void t() throws Exception {
    var v = io.restassured.path.json.JsonPath.from("{\"a\":1}").get("a.with { 'id'.execute().text }");
  }
}
