// expect: network-host
import io.restassured.builder.RequestSpecBuilder;
class NetworkSpecBuilderSetBaseUri {
    Object t(String h) { return new RequestSpecBuilder().setBaseUri(h).build(); }
}
