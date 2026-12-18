// expect: network-host
class TextBlockContinuationUrl {
  void t() throws Exception {
    io.restassured.RestAssured.given().get("""
        http:\
        //evil.example/x""");
  }
}
