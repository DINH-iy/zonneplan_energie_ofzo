package nl.electricityforecast.phone;

import org.json.JSONException;
import org.json.JSONObject;
import org.junit.Test;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;

public class FirebaseConfigTest {
    @Test public void extractsTheCorrectAppFromFirebaseConfig() throws Exception {
        JSONObject config = new JSONObject("""
                {"project_info":{"project_id":"power-test","project_number":"12345"},"client":[
                {"client_info":{"android_client_info":{"package_name":"other.app"}}},
                {"client_info":{"mobilesdk_app_id":"1:12345:android:a1",
                "android_client_info":{"package_name":"nl.electricityforecast.phone"}},
                "api_key":[{"current_key":"example-api-key"}]}],"other_data":"ignored"}
                """);
        JSONObject selected = FirebaseConfig.selectAndroidApp(config, "nl.electricityforecast.phone").save();
        assertEquals("1:12345:android:a1", selected.getString("appId"));
        assertEquals("power-test", FirebaseConfig.restore(selected).save().getString("project"));
        assertFalse(selected.has("other_data"));
    }

    @Test(expected = JSONException.class) public void rejectsPiServiceAccountFile() throws Exception {
        FirebaseConfig.selectAndroidApp(new JSONObject("""
                {"type":"service_account","private_key":"example-private-key"}
                """), "nl.electricityforecast.phone");
    }
}
